/*
    Integration Script for PixInsight CLI.

    Does what WBPP does after registration, for each filter/exposure group:
      1. (local normalization) a quick first-pass ImageIntegration -> LN
         reference, then LocalNormalization of every frame against it (.xnml)
      2. final ImageIntegration, with LN data if made, the group's weighting
         and the rejection algorithm chosen by Python from the frame count
      3. (drizzle) the final integration also writes rejection data into the
         frames' .xdrz files (made by StarAlignment at registration), then
         DrizzleIntegration produces a second, drizzled master

    Reads configuration from C:/Temp/PixStack/params.json:
    {
      "ln_dir": "...",            // where .xnml files, LN references and weight CSVs go
      "ln_scale": 1024,
      "groups": [
        { "name": "...", "files": [...], "output_path": ".../masterLight_....xisf",
          "rejection": "NoRejection" | "PercentileClip" | "SigmaClip" | "WinsorizedSigmaClip" |
                       "AveragedSigmaClip" | "LinearFit" | "ESD" | "RCR",
          "rejection_params": { "sigmaLow": 4, "sigmaHigh": 3, ... },   // ImageIntegration parameter names
          "local_normalization": true,
          "rejection_maps": true,     // keep the rejection maps in the master XISF
          "console_log": ".../x.log", // save this group's PixInsight console output there
          "weighting": "psf_signal" | "none" | "csv",
          "weights": { "<file>": 0.83, ... },            // with "csv"
          "drizzle": { "files": [".xdrz per file"], "output_path": "...", "scale": 2,
                       "drop_shrink": 0.9, "kernel": "square" | "circular" | "gaussian" } | null }
      ]
    }
    Writes C:/Temp/PixStack/integration_result.json with per-group status,
    then C:/Temp/PixStack/integration_complete.tmp ("done" or "error: ...").
*/

function readJson(path) {
    if (!File.exists(path)) {
        throw new Error("Missing JSON file: " + path);
    }
    return JSON.parse(File.readTextFile(path));
}

function writeText(path, text) {
    let file = new File();
    file.createForWriting(path);
    file.outTextLn(text);
    file.close();
}

function ensureDir(dir) {
    if (!File.directoryExists(dir)) {
        File.createDirectory(dir, true);
    }
}

// Process enumeration constants: on the prototype in plain PJSR, sometimes static.
function enumOf(proc, name) {
    let value = proc.prototype[name];
    if (value === undefined) {
        value = proc[name];
    }
    if (value === undefined) {
        throw new Error(proc.name + " has no constant '" + name + "' in this PixInsight version.");
    }
    return value;
}

// PJSR silently accepts any property name; warn about ones the process doesn't have.
function set(P, name, value) {
    if (P[name] === undefined) {
        Console.warningln("** " + P.constructor.name + " has no parameter '" + name + "'; it has no effect.");
    }
    P[name] = value;
}

function rejectionEnum(name) {
    switch (name) {
        case "NoRejection": return enumOf(ImageIntegration, "NoRejection");
        case "PercentileClip": return enumOf(ImageIntegration, "PercentileClip");
        case "SigmaClip": return enumOf(ImageIntegration, "SigmaClip");
        case "AveragedSigmaClip": return enumOf(ImageIntegration, "AveragedSigmaClip");
        case "LinearFit": return enumOf(ImageIntegration, "LinearFit");
        case "ESD": return enumOf(ImageIntegration, "Rejection_ESD");
        case "RCR": return enumOf(ImageIntegration, "Rejection_RCR");
        default: return enumOf(ImageIntegration, "WinsorizedSigmaClip");
    }
}

function kernelEnum(name) {
    switch (name) {
        case "circular": return enumOf(DrizzleIntegration, "Kernel_Circular");
        case "gaussian": return enumOf(DrizzleIntegration, "Kernel_Gaussian");
        default: return enumOf(DrizzleIntegration, "Kernel_Square");
    }
}

function saveAndClose(id, outputPath) {
    let win = ImageWindow.windowById(id);
    if (win.isNull) {
        throw new Error("No integrated image to save as " + outputPath);
    }
    win.saveAs(outputPath, false, false, false, false);
    win.forceClose();
}

// The master with its rejection maps as further images of the same XISF, as WBPP does:
// "integration" (keywords and properties as saveAs would write them), "rejection_low",
// "rejection_high" and, with linear fit clipping, "slope_map". Readers take the first image.
function saveWithRejectionMaps(P, outputPath) {
    let win = ImageWindow.windowById(P.integrationImageId);
    if (win.isNull) {
        throw new Error("No integrated image to save as " + outputPath);
    }
    let view = win.mainView;
    let F = new FileFormat(".xisf", false, true);
    let f = new FileFormatInstance(F);
    if (!f.create(outputPath, "")) {
        throw new Error("Could not create " + outputPath);
    }
    let d = new ImageDescription;
    d.bitsPerSample = 32;
    d.ieeefpSampleFormat = true;
    if (!f.setOptions(d)) {
        throw new Error("Could not set the XISF options for " + outputPath);
    }
    f.keywords = win.keywords;
    f.setImageId("integration");
    let props = view.properties;
    for (let i = 0; i < props.length; ++i) {
        let id = props[i];
        if (id.indexOf("XISF:") == 0 || id == "Image:Id") {
            continue;   // the file's own, written anew
        }
        f.writeImageProperty(id, view.propertyValue(id), view.propertyType(id));
    }
    if (!f.writeImage(view.image)) {
        throw new Error("Could not write " + outputPath);
    }
    let maps = [["rejection_low", P.lowRejectionMapImageId], ["rejection_high", P.highRejectionMapImageId],
                ["slope_map", P.slopeMapImageId]];
    f.keywords = [];
    for (let i = 0; i < maps.length; ++i) {
        let m = maps[i][1] ? ImageWindow.windowById(maps[i][1]) : null;
        if (m == null || m.isNull) {
            continue;
        }
        f.setImageId(maps[i][0]);
        if (!f.writeImage(m.mainView.image)) {
            throw new Error("Could not write the " + maps[i][0] + " map into " + outputPath);
        }
    }
    f.close();
    win.forceClose();
}

function closeIfOpen(id) {
    if (id) {
        let win = ImageWindow.windowById(id);
        if (!win.isNull) {
            win.forceClose();
        }
    }
}

// opts: { xnml: [...] | null, weighting, weightsCsv, drizzle: [.xdrz per file] | null }
function integrate(files, rejection, outputPath, opts) {
    var P = new ImageIntegration;
    P.images = files.map(function (f, i) {
        return [true, f, opts.drizzle ? opts.drizzle[i] : "", opts.xnml ? opts.xnml[i] : ""];
    });
    set(P, "combination", enumOf(ImageIntegration, "Average"));
    if (opts.xnml) {
        set(P, "normalization", enumOf(ImageIntegration, "LocalNormalization"));
        set(P, "rejectionNormalization", enumOf(ImageIntegration, "LocalRejectionNormalization"));
    } else {
        set(P, "normalization", enumOf(ImageIntegration, "AdditiveWithScaling"));
        set(P, "rejectionNormalization", enumOf(ImageIntegration, "Scale"));
    }
    if (opts.weighting === "none") {
        set(P, "weightMode", enumOf(ImageIntegration, "DontCare"));
    } else if (opts.weighting === "csv") {
        set(P, "weightMode", enumOf(ImageIntegration, "CSVWeightsFile"));
        set(P, "csvWeightsFilePath", opts.weightsCsv);
    } else {
        set(P, "weightMode", enumOf(ImageIntegration, "PSFSignalWeight"));
    }
    set(P, "rejection", rejectionEnum(rejection));
    // the algorithm's thresholds (pcClipLow/High, sigmaLow/High, linearFitLow/High,
    // esdOutliersFraction, esdAlpha, rcrLimit), from Python
    let rp = opts.rejectionParams || {};
    for (let key in rp) {
        set(P, key, rp[key]);
    }
    // Registered frames are zero outside their footprint on the canvas, and in masked
    // trails; their edges are interpolated to tiny values. Range low (stacking.range_low,
    // just above 0) leaves all of them out of the rejection statistics and the average.
    set(P, "rangeClipLow", true);
    set(P, "rangeLow", opts.rangeLow || 0.0);
    set(P, "generateRejectionMaps", !!opts.rejectionMaps);
    set(P, "generateDrizzleData", !!opts.drizzle);   // writes rejection data into the .xdrz files
    set(P, "generate64BitResult", false);
    set(P, "autoMemorySize", true);
    set(P, "noGUIMessages", true);
    set(P, "showImages", true);
    if (!P.executeGlobal()) {
        throw new Error("ImageIntegration failed for " + outputPath);
    }
    if (opts.rejectionMaps) {
        saveWithRejectionMaps(P, outputPath);
    } else {
        saveAndClose(P.integrationImageId, outputPath);
    }
    closeIfOpen(P.lowRejectionMapImageId);
    closeIfOpen(P.highRejectionMapImageId);
    closeIfOpen(P.slopeMapImageId);
}

function drizzle(xdrz, xnml, d) {
    var P = new DrizzleIntegration;
    P.inputData = xdrz.map(function (f, i) { return [true, f, xnml ? xnml[i] : ""]; });
    set(P, "scale", d.scale || 2);
    set(P, "dropShrink", d.drop_shrink == null ? 0.9 : d.drop_shrink);
    set(P, "kernelFunction", kernelEnum(d.kernel));
    set(P, "enableRejection", true);
    set(P, "enableImageWeighting", true);
    set(P, "useLUT", false);
    set(P, "noGUIMessages", true);
    set(P, "showImages", true);
    if (!P.executeGlobal()) {
        throw new Error("DrizzleIntegration failed for " + d.output_path);
    }
    saveAndClose(P.integrationImageId, d.output_path);
    closeIfOpen(P.weightImageId);
}

function writeWeightsCsv(path, files, weights) {
    let lines = files.map(function (f) {
        let w = weights[f];
        if (w === undefined) {
            throw new Error("No weight for " + f);
        }
        return f + ", " + w;
    });
    writeText(path, lines.join("\n"));
    return path;
}

function main() {
    Console.writeln("== Integration Script for PixInsight CLI ==");
    let configDir = "C:/Temp/PixStack/";
    let params = readJson(configDir + "params.json");
    ensureDir(params.ln_dir);

    let results = [];
    for (let g = 0; g < params.groups.length; ++g) {
        let group = params.groups[g];
        let useLN = group.local_normalization !== false;
        let dz = group.drizzle || null;
        if (group.console_log) {
            console.beginLog();   // this group's console output, saved with its stack log
        }
        Console.writeln("\n>> Group " + group.name + ": " + group.files.length + " frames, rejection " +
                        group.rejection + ", weighting " + (group.weighting || "psf_signal") +
                        (useLN ? ", local normalization" : "") + (dz ? ", drizzle " + dz.scale + "x" : ""));
        try {
            ensureDir(File.extractDrive(group.output_path) + File.extractDirectory(group.output_path));
            let files = group.files, xnml = null, xdrz = dz ? dz.files : null;

            if (useLN) {
                let lnRef = params.ln_dir + "/LN_Reference_" + group.name + ".xisf";
                integrate(group.files, group.rejection, lnRef, { xnml: null, weighting: "psf_signal", drizzle: null,
                                                                 rejectionParams: group.rejection_params,
                                                                 rangeLow: group.range_low });
                let made = group.files.map(function (f) { return params.ln_dir + "/" + File.extractName(f) + ".xnml"; });
                localNormalize(group.files, lnRef, params.ln_dir, params.ln_scale);
                files = []; xnml = []; let keptXdrz = [];
                for (let i = 0; i < group.files.length; ++i) {
                    if (File.exists(made[i])) {
                        files.push(group.files[i]);
                        xnml.push(made[i]);
                        if (xdrz) keptXdrz.push(xdrz[i]);
                    } else {
                        Console.warningln("No LN data for " + group.files[i] + "; leaving it out.");
                    }
                }
                if (xdrz) xdrz = keptXdrz;
            }
            if (files.length < 3) {
                throw new Error("Fewer than 3 frames to integrate.");
            }

            let weightsCsv = null;
            if (group.weighting === "csv") {
                weightsCsv = writeWeightsCsv(params.ln_dir + "/weights_" + group.name + ".csv", files, group.weights);
            }
            integrate(files, group.rejection, group.output_path,
                      { xnml: xnml, weighting: group.weighting, weightsCsv: weightsCsv, drizzle: xdrz,
                        rejectionParams: group.rejection_params, rejectionMaps: !!group.rejection_maps,
                        rangeLow: group.range_low });
            let result = { name: group.name, status: "ok", output_path: group.output_path, n_frames: files.length };

            if (dz) {
                try {
                    drizzle(xdrz, xnml, dz);
                    result.drizzle_path = dz.output_path;
                } catch (error) {
                    Console.criticalln("Drizzle for " + group.name + " failed: " + error.message);
                    result.drizzle_error = error.message;
                }
            }
            results.push(result);
        } catch (error) {
            Console.criticalln("Group " + group.name + " failed: " + error.message);
            results.push({ name: group.name, status: "error", error: error.message });
        }
        if (group.console_log) {
            try {
                File.writeFile(group.console_log, console.endLog());
                results[results.length - 1].console_log = group.console_log;
            } catch (error) {
                Console.warningln("Could not save the console log of " + group.name + ": " + error.message);
            }
        }
    }
    writeText(configDir + "integration_result.json", JSON.stringify(results, null, 2));
}

function localNormalize(files, referencePath, lnDir, scale) {
    var P = new LocalNormalization;
    P.referencePathOrViewId = referencePath;
    P.referenceIsView = false;
    P.targetItems = files.map(function (f) { return [true, f]; });
    set(P, "scale", scale);
    set(P, "generateNormalizedImages", enumOf(LocalNormalization, "GenerateNormalizedImages_Never"));
    set(P, "generateNormalizationData", true);
    set(P, "outputDirectory", lnDir);
    set(P, "overwriteExistingFiles", true);
    set(P, "noGUIMessages", true);
    P.executeGlobal();
}

try {
    main();
    writeText("C:/Temp/PixStack/integration_complete.tmp", "done");
} catch (error) {
    Console.criticalln("Integration failed: " + error.message);
    writeText("C:/Temp/PixStack/integration_complete.tmp", "error: " + error.message);
}
