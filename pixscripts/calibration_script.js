/*
    Calibration Script for PixInsight CLI.
    Reads configuration from JSON files:
    - input_files.json: array of input file paths
    - params.json: { master_flat: "...", master_dark: "...", output_dir: "...", prefix: "__DDMMYYYY_c",
                     evaluate: true }   (false: no noise/PSF evaluation, e.g. flats with a dark flat)
    Writes C:/Temp/PixStack/calibration_log.txt (this run's PixInsight console
    output, so failures can be diagnosed from Python), then
    C:/Temp/PixStack/calibration_complete.tmp containing "done" or "error: <message>".
*/

var SCRIPT_DIR = "C:/Temp/PixStack";

function writeText(path, text) {
    if (!File.directoryExists(SCRIPT_DIR)) {
        File.createDirectory(SCRIPT_DIR);
    }
    let file = new File();
    file.createForWriting(path);
    file.outTextLn(text);
    file.close();
}

function readJson(path) {
    if (!File.exists(path)) {
        throw new Error("Missing JSON file: " + path);
    }
    let text = File.readTextFile(path);
    return JSON.parse(text);
}

function main() {
    Console.writeln("== Calibration Script for PixInsight CLI ==");

    let configDir = "C:/Temp/PixStack/";
    let inputFilePath = configDir + "input_files.json";
    let paramFilePath = configDir + "params.json";

    // Load input light files
    let inputFiles = readJson(inputFilePath);
    if (!inputFiles || inputFiles.length < 1) {
        throw new Error("Need at least one input file.");
    }
    Console.writeln("Input files loaded: " + inputFiles.length);
    Console.writeln("First input file: " + inputFiles[0]);


    // Load master calibration files and output directory
    let params = readJson(paramFilePath);
    let masterFlatPath = params.master_flat;
    let masterDarkPath = params.master_dark;
    let outputDir = params.output_dir;
    let prefix = params.prefix;
    let evaluate = params.evaluate !== false;

    // Console.writeln("Input files:");
    // inputFiles.forEach(f => Console.writeln(" - " + f));

    // Set up ImageCalibration
    var P = new ImageCalibration;

    P.targetFrames = inputFiles.map(function (f) {
        return [
            true, // enabled
            f, // path
        ];
    });

    Console.writeln(P.targetFrames.length + " target frames loaded.");
    Console.writeln("Master flat: " + masterFlatPath);
    Console.writeln("Master dark: " + masterDarkPath);


    // PJSR silently accepts any property name, so a misspelt or renamed
    // parameter would just be ignored: set() warns about those instead.
    let unknown = [];
    function set(name, value) {
        if (P[name] === undefined) {
            unknown.push(name);
        }
        if (value === undefined) {
            Console.warningln("** No value for ImageCalibration." + name + " in this PixInsight version; not set.");
            return;
        }
        P[name] = value;
    }

    // Master dark and flat parameters
    set("masterBiasEnabled", false);
    set("masterDarkEnabled", false);
    set("masterFlatEnabled", false);
    if (masterDarkPath != null && masterDarkPath.length > 0) {
        set("masterDarkEnabled", true);
        set("masterDarkPath", masterDarkPath);
    }
    if (masterFlatPath != null && masterFlatPath.length > 0) {
        set("masterFlatEnabled", true);
        set("masterFlatPath", masterFlatPath);
    }

    // Calibration parameters: the master dark is used as is (no scaling)
    set("optimizeDarks", false);
    set("calibrationMode", ImageCalibration.prototype.CalibrateAndCorrect);
    set("flatNormalization", ImageCalibration.prototype.Median);
    set("useDarksForBias", false);
    set("useFlatsForBias", false);
    set("enableCFA", false);

    // Cosmetic correction parameters
    set("cosmeticCorrection", false);
    set("cosmeticCorrectionHigh", false);

    // Noise and signal evaluation (PSF signal weight etc. for later stages)
    set("evaluateNoise", evaluate);
    set("noiseEvaluationAlgorithm", ImageCalibration.prototype.NoiseEvaluation_MRS);
    set("evaluateSignal", evaluate);
    set("psfType", ImageCalibration.prototype.PSFType_Moffat4);

    // output parameters
    set("outputDirectory", outputDir);
    set("overwriteExistingFiles", true);
    set("outputPostfix", prefix);

    if (unknown.length > 0) {
        Console.warningln("** ImageCalibration has no parameter(s): " + unknown.join(", ") +
                          " -- they had no effect. Check pixscripts/calibration_script.js.");
    }

    // Execute
    Console.writeln(">> Running ImageCalibration...");
    if (!P.executeGlobal()) {
        throw new Error("ImageCalibration reported failure");
    }
    Console.writeln(">> ImageCalibration completed.");
}

console.beginLog();
let signal = "done";
try {
    main();
} catch (error) {
    Console.criticalln("Calibration failed: " + error.message);
    signal = "error: " + error.message;
}
let log = console.endLog();   // a ByteArray of the console text
try {
    let file = new File();
    file.createForWriting(SCRIPT_DIR + "/calibration_log.txt");
    if (typeof log === "string") {
        file.outText(log);
    } else {
        file.write(log);
    }
    file.close();
} catch (error) {
    Console.warningln("Could not write the calibration log: " + error.message);
}
writeText(SCRIPT_DIR + "/calibration_complete.tmp", signal);