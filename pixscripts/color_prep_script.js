/*
    Colour-image preparation for PixInsight CLI (SkyStack colour step only;
    never run on the masters themselves -- the inputs here are copies).

    1. Autocrop: one rectangle for all channels, inside the area every
       channel covers (registration leaves empty borders: 0, or a constant
       since PixInsight 1.9.x), like WBPP's autocrop after integration.
    2. Gradient removal on each (linear) channel with PixInsight's
       GradientCorrection process, or GraXpert while it's still installed
       (without it, GradientCorrection is used instead).

    Reads C:/Temp/PixStack/color_prep_params.json:
    {
      "items": [ { "input": ".../H.xisf", "output": ".../prepared/H.xisf" } ],
      "crop": { "enabled": true, "tolerance": 0.002, "margin": 4 },
      "gradient": { "method": "gradient_correction" | "ai" | "sample_free" | "none",
                    "gc_params": { GradientCorrection parameters },
                    "correction": "Subtraction", "smoothing": 0.0, "app_path": "" }   (GraXpert)
    }
    Writes C:/Temp/PixStack/color_prep_result.json
      { "crop": [x0, y0, x1, y1] | null, "size": [w, h], "items": [ { "input", "output", "gradient" } ] }
    then C:/Temp/PixStack/color_prep_complete.tmp ("done" or "error: ...").
*/

var DIR = "C:/Temp/PixStack/";

function writeText(path, text) {
    let f = new File(); f.createForWriting(path); f.outTextLn(text); f.close();
}

function openImage(path, id) {
    let w = ImageWindow.open(path);
    if (w.length < 1 || w[0].isNull) throw new Error("Could not open " + path);
    // a master can hold its rejection maps as further images: only the first is wanted
    for (let i = 1; i < w.length; ++i) w[i].forceClose();
    w[0].mainView.id = id;
    return w[0];
}

// Fraction of samples <= 0 on one row (horizontal) or column of `img` within [a, b).
function badFraction(img, horizontal, index, a, b) {
    let n = b - a;
    if (n <= 0) return 0;
    let samples = new Float32Array(n);
    let rect = horizontal ? new Rect(a, index, b, index + 1) : new Rect(index, a, index + 1, b);
    img.getSamples(samples, rect, 0);
    let bad = 0;
    for (let i = 0; i < n; ++i)
        if (!(samples[i] > 0)) ++bad;   // also catches NaN
    return bad / n;
}

// The constant ImageIntegration (PixInsight 1.9.x) can put where no frame has data,
// instead of 0: the most common exact value on the outermost rows/columns of channel c,
// when it's common there and darker than the median. null if there is none. Same rule
// as border_fill() in skystack/acp_export.py.
function borderFill(img, c) {
    // a plain object, not a Map: PixInsight's JavaScript engine has no Map.forEach
    let w = img.width, h = img.height, counts = {}, total = 0, best = null, bestN = 0;
    let add = (rect, n) => {
        let s = new Float32Array(n);
        img.getSamples(s, rect, c);
        for (let i = 0; i < n; ++i) {
            ++total;
            if (!(s[i] > 0)) continue;
            let k = "v" + s[i], m = (counts[k] || 0) + 1;
            counts[k] = m;
            if (m > bestN) { best = s[i]; bestN = m; }
        }
    };
    add(new Rect(0, 0, w, 1), w);
    add(new Rect(0, h - 1, w, h), w);
    add(new Rect(0, 0, 1, h), h);
    add(new Rect(w - 1, 0, w, h), h);
    if (best === null || bestN < Math.max(16, 0.05 * total)) return null;
    img.selectedChannel = c;
    let median = img.median();
    img.resetSelections();
    return best < median ? best : null;
}

// PixelMath for one channel of a view: 0 where it's empty (its border fill), else itself.
function dataTerm(ref, fill) {
    if (fill === null) return ref;
    // the fill was read as float32: allow for the rounding of a 64-bit comparison
    return format("iif(abs(%s - %.10e) <= %.3e, 0, %s)", ref, fill, Math.abs(fill) * 1e-6, ref);
}

// Largest-ish rectangle with (almost) no empty pixels: peel the worst edge off until
// every edge is within tolerance, then a small safety margin.
function commonArea(minImage, tolerance, margin) {
    let x0 = 0, y0 = 0, x1 = minImage.width, y1 = minImage.height;
    while (x1 - x0 > 16 && y1 - y0 > 16) {
        let edges = [
            badFraction(minImage, true, y0, x0, x1),        // top
            badFraction(minImage, true, y1 - 1, x0, x1),    // bottom
            badFraction(minImage, false, x0, y0, y1),       // left
            badFraction(minImage, false, x1 - 1, y0, y1)    // right
        ];
        let worst = 0;
        for (let i = 1; i < 4; ++i) if (edges[i] > edges[worst]) worst = i;
        if (edges[worst] <= tolerance) break;
        if (worst == 0) ++y0; else if (worst == 1) --y1; else if (worst == 2) ++x0; else --x1;
    }
    x0 += margin; y0 += margin; x1 -= margin; y1 -= margin;
    return [x0, y0, x1, y1];
}

function cropTo(win, r) {
    let P = new Crop;
    P.mode = Crop.prototype.AbsolutePixels;
    P.leftMargin = -r[0];
    P.topMargin = -r[1];
    P.rightMargin = -(win.mainView.image.width - r[2]);
    P.bottomMargin = -(win.mainView.image.height - r[3]);
    P.executeOn(win.mainView, false);
}

// PixInsight's own GradientCorrection, with its defaults unless gc_params says otherwise.
function gradientCorrection(win, g) {
    if (typeof GradientCorrection === "undefined")
        throw new Error("the GradientCorrection process is not installed (PixInsight 1.8.9-2 or later)");
    let P = new GradientCorrection;
    let extra = g.gc_params || {};
    for (let k in extra) {
        if (!(k in P)) throw new Error("GradientCorrection has no parameter " + k);
        P[k] = extra[k];
    }
    P.generateGradientModel = false;     // correct the image in place, nothing else
    P.generateSimpleModel = false;
    P.generateProtectionMasks = false;
    P.executeOn(win.mainView, false);
}

// Returns the status for the result file.
function removeGradient(win, g) {
    if (g.method == "gradient_correction") {
        gradientCorrection(win, g);
        return "ok";
    }
    if (typeof GraXpert === "undefined") {   // GraXpert is leaving PixInsight: use the built-in tool
        console.warningln("The GraXpert process is not installed: using GradientCorrection instead");
        gradientCorrection(win, g);
        return "ok (GradientCorrection: GraXpert not installed)";
    }
    let P = new GraXpert;
    P.backgroundExtraction = g.method == "ai";
    P.backgroundExtractionSampleFree = g.method == "sample_free";
    P.denoising = false;
    P.deconvolution = false;
    P.correction = g.correction || "Subtraction";
    P.smoothing = g.smoothing || 0.0;
    P.createBackground = false;
    P.replaceImage = true;
    P.showLogs = false;
    if (g.app_path) P.appPath = g.app_path;
    P.executeOn(win.mainView, false);
}

function main() {
    let params = JSON.parse(File.readTextFile(DIR + "color_prep_params.json"));
    let wins = [];
    for (let i = 0; i < params.items.length; ++i)
        wins.push(openImage(params.items[i].input, "SKY_PREP_" + i));
    let result = { crop: null, size: null, items: [] };

    if (params.crop && params.crop.enabled) {
        let w = wins[0].mainView.image.width, h = wins[0].mainView.image.height;
        let same = wins.every(x => x.mainView.image.width == w && x.mainView.image.height == h);
        if (!same) {
            console.warningln("Autocrop skipped: the channels have different sizes");
        } else {
            // min over every channel (and every colour channel of each): empty where any is
            // empty, a border filled with a constant included
            let parts = [];
            for (let x of wins) {
                let img = x.mainView.image, id = x.mainView.id;
                for (let c = 0; c < img.numberOfNominalChannels; ++c) {
                    let fill = borderFill(img, c);
                    if (fill !== null)
                        console.noteln(format("Autocrop: %s channel %d has its empty area filled with %.6g",
                                              id, c, fill));
                    parts.push(dataTerm(img.isColor ? id + "[" + c + "]" : id, fill));
                }
            }
            let P = new PixelMath;
            P.expression = parts.length > 1 ? "min(" + parts.join(",") + ")" : parts[0];
            P.useSingleExpression = true;
            P.createNewImage = true;
            P.showNewImage = false;
            P.newImageId = "SKY_PREP_MIN";
            P.newImageColorSpace = PixelMath.prototype.Gray;
            P.executeOn(wins[0].mainView, false);
            let minWin = ImageWindow.windowById("SKY_PREP_MIN");
            let r = commonArea(minWin.mainView.image, params.crop.tolerance || 0.002, params.crop.margin || 0);
            minWin.forceClose();
            console.noteln(format("Autocrop: %d x %d -> x %d..%d, y %d..%d (%d x %d)",
                                  w, h, r[0], r[2], r[1], r[3], r[2] - r[0], r[3] - r[1]));
            for (let i = 0; i < wins.length; ++i) cropTo(wins[i], r);
            result.crop = r;
            result.size = [w, h];
        }
    }

    for (let i = 0; i < wins.length; ++i) {
        let item = params.items[i], status = "off";
        if (params.gradient && params.gradient.method && params.gradient.method != "none") {
            try {
                status = removeGradient(wins[i], params.gradient);
            } catch (e) {
                status = "error: " + e;
                console.warningln("Gradient removal failed on " + item.input + ": " + e);
            }
        }
        if (!wins[i].saveAs(item.output, false, false, false, false))
            throw new Error("Could not save " + item.output);
        result.items.push({ input: item.input, output: item.output, gradient: status });
        wins[i].forceClose();
    }
    writeText(DIR + "color_prep_result.json", JSON.stringify(result));
}

try {
    main();
    writeText(DIR + "color_prep_complete.tmp", "done");
} catch (e) {
    writeText(DIR + "color_prep_complete.tmp", "error: " + e);
}
