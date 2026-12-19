/*
    Narrowband into broadband, on the linear (prepared, continuum-subtracted) channels,
    for the colour step (SkyStack). Never run on the masters themselves.

    Each output channel is one PixelMath expression over the input channels, e.g.
        R' = R + 1.0*(H - med(H))         (Ha into red)
        L' = L + 1.0*(H - med(H))         (Ha detail into the luminance layer)
    The outputs are plain mono R, G, B (and L) files that AutoIntegrate then
    processes in its standard RGB / LRGB workflow.

    Reads C:/Temp/PixStack/color_combine_params.json:
    {
      "inputs":  { "SKY_C_R": ".../R.xisf", "SKY_C_H": ".../H_contsub.xisf", ... },
      "outputs": [ { "channel": "R", "expression": "SKY_C_R + 1*(SKY_C_H - med(SKY_C_H))",
                     "base": "SKY_C_R", "path": ".../Master_R.xisf" } ]
    }
    Writes C:/Temp/PixStack/color_combine_complete.tmp ("done" or "error: ...").
*/

var DIR = "C:/Temp/PixStack/";

function writeText(path, text) {
    let f = new File(); f.createForWriting(path); f.outTextLn(text); f.close();
}

function main() {
    let params = JSON.parse(File.readTextFile(DIR + "color_combine_params.json"));
    let opened = [];
    try {
        for (let id in params.inputs) {
            let w = ImageWindow.open(params.inputs[id]);
            if (w.length < 1 || w[0].isNull) throw new Error("Could not open " + params.inputs[id]);
            // a master can hold its rejection maps as further images: only the first is wanted
            for (let i = 1; i < w.length; ++i) w[i].forceClose();
            w[0].mainView.id = id;
            opened.push(w[0]);
        }
        for (let i = 0; i < params.outputs.length; ++i) {
            let out = params.outputs[i];
            let base = View.viewById(out.base);
            if (base == null || base.isNull) throw new Error("No input view " + out.base);
            let id = "SKY_OUT_" + out.channel;
            let P = new PixelMath;
            P.expression = out.expression;
            P.useSingleExpression = true;
            P.rescale = false;
            P.truncate = true;            // keep [0, 1]
            P.createNewImage = true;
            P.showNewImage = false;
            P.newImageId = id;
            P.newImageColorSpace = PixelMath.prototype.Gray;
            P.newImageSampleFormat = PixelMath.prototype.f32;
            console.noteln("SkyStack combine " + out.channel + " = " + out.expression);
            P.executeOn(base, false);
            let w = ImageWindow.windowById(id);
            if (w == null || w.isNull) throw new Error("PixelMath made no image for " + out.channel);
            w.keywords = base.window.keywords;     // FILTER, EXPTIME... from the broadband channel
            if (!w.saveAs(out.path, false, false, false, false)) throw new Error("Could not save " + out.path);
            w.forceClose();
        }
    } finally {
        for (let i = 0; i < opened.length; ++i) if (!opened[i].isNull) opened[i].forceClose();
    }
}

try {
    main();
    writeText(DIR + "color_combine_complete.tmp", "done");
} catch (e) {
    writeText(DIR + "color_combine_complete.tmp", "error: " + e);
}
