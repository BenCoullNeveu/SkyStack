/*
    Colour-image finish for PixInsight CLI (e.g. Enhanced SHO), on AutoIntegrate's
    stretched result -- never on the masters.

    1. Contrast: a gentle S curve on the lightness/RGB (CurvesTransformation K).
    2. Saturation through a lightness mask: the boost goes into the nebula and
       stars, not into the dark background. The mask ramps from just above the
       background level (median + k * MAD of the lightness) to `ramp` above it,
       softened with a small blur.

    Reads C:/Temp/PixStack/color_finish_params.json:
    { "input": ".../AutoRGB_enh.xisf", "output_xisf": "...", "output_jpg": "...",
      "contrast": 0.03, "saturation": 0.25, "mask_k": 3.0, "mask_ramp": 0.2 }
    Writes C:/Temp/PixStack/color_finish_complete.tmp ("done" or "error: ...").
*/

var DIR = "C:/Temp/PixStack/";

function writeText(path, text) {
    let f = new File(); f.createForWriting(path); f.outTextLn(text); f.close();
}

function pixelMath(view, expression, newId) {
    let P = new PixelMath;
    P.expression = expression;
    P.useSingleExpression = true;
    P.rescale = false;
    P.truncate = true;
    if (newId) {
        P.createNewImage = true;
        P.showNewImage = false;
        P.newImageId = newId;
        P.newImageColorSpace = PixelMath.prototype.Gray;
    }
    P.executeOn(view, false);
    return newId ? ImageWindow.windowById(newId) : null;
}

function main() {
    let p = JSON.parse(File.readTextFile(DIR + "color_finish_params.json"));
    let w = ImageWindow.open(p.input);
    if (w.length < 1 || w[0].isNull) throw new Error("Could not open " + p.input);
    let win = w[0];
    win.mainView.id = "SKY_FINISH";
    let view = win.mainView;

    if (p.contrast > 0) {
        let c = p.contrast;
        let K = new CurvesTransformation;
        K.K = [[0, 0], [0.25, 0.25 - c], [0.75, 0.75 + c], [1, 1]];
        K.executeOn(view, false);
    }

    if (p.saturation > 0 && view.image.isColor) {
        let maskWin = pixelMath(view, "CIEL($T)", "SKY_FINISH_MASK");
        let m = maskWin.mainView.image;
        let lo = m.median() + (p.mask_k || 3.0) * 1.4826 * m.MAD();
        let hi = Math.min(1, lo + (p.mask_ramp || 0.2));
        console.noteln(format("Saturation mask: lightness %.4f (background) .. %.4f (full boost)", lo, hi));
        pixelMath(maskWin.mainView, format("min(1, max(0, ($T - %.6f) / %.6f))", lo, Math.max(hi - lo, 1e-4)));
        let blur = new Convolution;
        blur.mode = Convolution.prototype.Parametric;
        blur.sigma = 2.0;
        blur.executeOn(maskWin.mainView, false);

        win.mask = maskWin;
        win.maskEnabled = true;
        win.maskInverted = false;
        win.maskVisible = false;
        let s = p.saturation;
        let S = new CurvesTransformation;
        S.S = [[0, 0], [0.5, Math.min(1, 0.5 * (1 + s))], [1, 1]];
        S.executeOn(view, false);
        win.removeMask();
        maskWin.forceClose();
    }

    if (!win.saveAs(p.output_xisf, false, false, false, false)) throw new Error("Could not save " + p.output_xisf);
    if (!win.saveAs(p.output_jpg, false, false, false, false)) throw new Error("Could not save " + p.output_jpg);
    win.forceClose();
}

try {
    main();
    writeText(DIR + "color_finish_complete.tmp", "done");
} catch (e) {
    writeText(DIR + "color_finish_complete.tmp", "error: " + e);
}
