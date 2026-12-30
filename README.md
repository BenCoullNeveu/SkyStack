# SkyStack

Small automation toolkit for stacking and calibrating astrophotography FITS frames using PixInsight CLI.

## Quick overview

- Transfer/organize frames from Dropbox: [auto_transfer.py](auto_transfer.py)  
- Build master calibration frames (flats/darks): [stack_flats.py](stack_flats.py), [stack_darks.py](stack_darks.py) which reuse shared logic in [stack_calibration_frames.py](stack_calibration_frames.py)  
- Calibrate light frames and create reports/plots: [calibrate_images.py](calibrate_images.py)  
- PixInsight automation JS scripts used by the CLI wrapper: [pixscripts/basic_stack_script.js](pixscripts/basic_stack_script.js), [pixscripts/calibration_script.js](pixscripts/calibration_script.js)

Core helpers are in the `astro_utils` package:
- Config loader: [`astro_utils.config_loader.load_config`](astro_utils/config_loader.py) ([file](astro_utils/config_loader.py))  
- File operations: [`astro_utils.file_ops.ensure_dir`](astro_utils/file_ops.py), [`astro_utils.file_ops.get_target_name`](astro_utils/file_ops.py) ([file](astro_utils/file_ops.py))  
- FITS header helpers: [`astro_utils.fits_helpers.read_fits_header_info`](astro_utils/fits_helpers.py) ([file](astro_utils/fits_helpers.py))  
- PixInsight CLI wrapper: [`astro_utils.pixinsight_cli.stack_with_pixinsight`](astro_utils/pixinsight_cli.py), [`astro_utils.pixinsight_cli.calibrate_with_pixinsight`](astro_utils/pixinsight_cli.py) (`astro_utils/pixinsight_cli.py`)

Config file: [config.yaml](config.yaml) — edit paths, tolerances and behavior there (PixInsight CLI path, base directories, tolerances, etc.).

```mermaid
     flowchart LR
    subgraph A["Pier PC"]
      direction LR
      A1["Images Saved to Dropbox"]
    end

    subgraph B["Compute Station"]
      direction LR
      B1["Auto Transfer Files to Compute Station"]
      subgraph B2["Master File Calibration and Stacking"]
        B3["Hello"]
      end
    end

    A --> B


    subgraph P["PRE-PROCESSING"]
        direction LR
        P1["Triage / QC"] --> P2["Calibrate"] --> P3["ASTAP / WCS"]
    end

    B --> P1

    subgraph S["SCIENCE PROCESSING"]
        direction LR
        S1["Photometry"]
        S2["Moving Objects"]
        S3["Transients"]
    end

    P3 --> S1
    P3 --> S2
    P3 --> S3

    subgraph R["RESULTS"]
        direction LR
        R1["Results Database"] --> R2["Night Report"]
        R1 --> R3["Candidate Objects"]
    end

    S1 --> R1
    S2 --> R1
    S3 --> R1
```

## Pipeline (`run_routine.py`)

```sh
python run_routine.py run    -t "M 31" [-s 2024-12-05 ...] --triage local   # everything, reviewing here
python run_routine.py run    -t "M 31" --triage send     # up to sending the triage page to reviewers
python run_routine.py finish -t "M 31" decisions.json [...]  # once reviewers send decisions back
python run_routine.py status -t "M 31"                       # what each stage last did
```

The order is:

1. transfer from Dropbox *(optional, `--skip-transfer`)*
2. master darks, then flats *(optional, `--skip-masters`)*
3. **calibrate** the lights
4. **measure** the calibrated lights with SubframeSelector *(`--skip-measure`)*
5. **reference** (plate-solved canvas)
6. **register**
7. **triage**: blink + subframe selector. `--triage local` opens the tool on this computer and, after
   *Finish review*, carries on with 8–10; `--triage send` sends the page to reviewers and stops
   (`finish` picks up from there). `--triage auto` triages without a review (the page's suggested cuts,
   below) and carries on through the colour image(s), but never exports: the default for client targets
8. **stack**
9. **postprocess**, e.g. BlurXTerminator *(optional, `--postprocess`)*
   then **continuum** subtraction and **color** images *(optional, `--continuum`, `--color`, `--combo`)*
10. **export** the client zip *(`--export`; by default only for `client_export.client_targets`)*

Every stage is also its own subcommand (`python run_routine.py -h`), e.g. `triage --local` to review
frames already registered. `-s/--session` limits a run to session folders under `LIGHT/<target>/`.

Folder names below are the older layout's (`REGISTERED/<target>/...`); with `data_root` (see
**Folder layout**) they are `REFERENCE/`, `WORK/registered/`, `WORK/kept/`, `WORK/rejected/`, `TRIAGE/`,
`MASTERS/`, `WORK/ln/` and `PROCESSED/` under `Data/<target>/`.

| Stage | What it does | Output (under `REGISTERED/<target>/`) |
|---|---|---|
| measure | PixInsight SubframeSelector on the calibrated lights: FWHM, eccentricity, stars, PSF signal weight, PSF SNR, noise, ... ([pixscripts/measure_script.js](pixscripts/measure_script.js)). Stored in `skystack.db`, keyed by the raw frame, so they follow it through registration. | `skystack.db` |
| reference | Plate solves every calibrated frame with ASTAP and builds a canvas covering the **union** (or **intersection**, `registration.canvas`) of their footprints. One real frame is resampled onto it as the reference. `--reference-frame FILE` registers against a chosen light instead. | `reference/` |
| register | PixInsight StarAlignment of all calibrated lights onto the reference ([pixscripts/registration_script.js](pixscripts/registration_script.js)). | `registered/` |
| triage | Builds **one self-contained HTML page** of auto-stretched previews. Blink with ←/→/Space, reject with X. The **subframe selector** on the right shows a histogram of a metric for the current frame's filter/exposure group, with its bin highlighted; cuts set there reject frames in the blink view too (X keeps one anyway). Finishing shows a per-filter summary. Sent pages download a small `decisions.json`, copied via `remote_triage.outbox_dir` / Discord (`SKYSTACK_DISCORD_WEBHOOK`); local review posts the decisions straight back and closes. | `triage/` |
| triage (auto) | No page, no review: per filter/exposure, rejects eccentricity above 0.65, star counts below median − 1.5σ and FWHM above median + 2σ (robust σ, like the page's **Suggest all**; `auto_triage.rules`), keeps frames without metrics, and saves the result as a decisions file (`TRIAGE/decisions/<session>_auto.json`). Rejected frames always go to `REJECTED/`, never deleted. Then stack → post-process → continuum → colour image(s) → ACP, and no client export, so the result can be checked (and raw files added) first. Client targets triage this way by default (`auto_triage.client_targets`; `auto_triage.color` makes the colour image even when `color_image.after_stack` is off). The manual triage is the backup for clouds and the like: the Triage tab opens it on all registered frames, starting from the automatic decisions; when that review stacks, its results replace the automatic triage's, whose masters, post-processed and continuum-subtracted masters and colour images are removed (Recycle Bin unless `stacking.remove_superseded_permanently`). `triage --auto` runs it alone. | `triage/decisions/` |
| Full automatique | One switch in the dashboard's sidebar (owner), off by default; off, nothing changes. On, after the daily transfer each client target that got new lights runs on alone, one queued job at a time: measure → reference → register → auto triage → stack → post-process → continuum → colour → client zip → delivery prepared on the site. The client sees nothing until the delivery is validated on the site. The auto triage then makes two more cuts, against the frame's own night: background above median + 4σ and PSF SNR below median − 4σ, each at least 30 % away from the median (`auto_triage.rules`: `median_sigma`, `psf_snr_sigma`, `snr_sigma`, `min_deviation`). A target waits for a review, with the reason in the dashboard (and on Discord if a webhook is set), when a filter has over 40 % of its frames rejected or fewer than `stacking.min_frames` left, when over 20 % of the frames have no metrics (`full_auto.max_unmeasured`), when the transfer or calibration was incomplete, when a framing choice is needed, or when a step fails. Nothing is moved when it stops at the triage: the manual triage opens on all the frames. **Done** in the dashboard says it's been reviewed; until then new lights don't start it again. A night veiled from start to end trips no relative cut: compare the medians per night shown there. Code: `skystack/full_auto.py`. | `pipeline_jobs/full_auto*.json` |
| apply-triage | Checks the decision file(s) against the package they belong to. A frame any reviewer (or cut) rejected is rejected. | `BLINKED/`, `REJECTED/` |
| stack | For each filter/exposure group: (local normalization: first-pass integration → LocalNormalization) → final ImageIntegration with rejection chosen by frame count ([pixscripts/integration_script.js](pixscripts/integration_script.js)). Options (`stacking` in config, `--weighting`, `--[no-]local-normalization`, `--drizzle …`, or step 8 in the dashboard): **weighting** — PixInsight's PSF signal weight, none, or a formula preset over the measured metrics (`nebula`, `galaxy`, `custom`; WBPP's formula, [skystack/weighting.py](skystack/weighting.py)); **pixel rejection** — auto by frame count, or none / percentile / sigma / winsorized / averaged sigma / linear fit / ESD / RCR with editable thresholds (WBPP's defaults; `--rejection`, `--rejection-param sigmaHigh=2.5`); **local normalization** on/off; **drizzle** (scale, drop shrink, kernel) for an extra `…_drizzle2x.xisf` master, from the `.xdrz` drizzle data StarAlignment writes at registration (it travels with each frame through triage). Previous masters are kept in `master/superseded/` (remove them in Masters & export > Earlier stacks, or `remove-stacks -t <target> [--keep N] [--permanent]`; to keep only the newest N after every stack, set it per target there or `stacking.keep_superseded`. Removed stacks go to the Recycle Bin unless permanent, and are logged in `LOGS/removed_stacks.json`; stack logs and frames stay, so they can be re-stacked); previews go to `master/previews/`. After any stack, every master is also pushed to Astro Coverage Planner (`acp_export.dir`, cropped and plate-solved; on by default: `acp_export.after_stack`, `--no-acp`, or step 12 in the dashboard). | `master/`, `ln/` |
| postprocess | Presets applied in order to the masters, e.g. BlurXTerminator correct-only ([skystack/postprocess.py](skystack/postprocess.py), [pixscripts/postprocess_script.js](pixscripts/postprocess_script.js)). Manually processed files can be saved here too. | `processed/` |
| continuum | Continuum subtraction of the narrowband masters with NightPhotons' PhotometricContinuumSubtraction (ships with PixInsight; [skystack/continuum.py](skystack/continuum.py)): Ha − R and OIII − G+B by default (`continuum.broadband`). With several broadband channels, PCS fits a weight for each from star photometry and subtracts the weighted continuum. Writes `_contsub` (stars kept) and, with `--star-removal starxterminator|starnet2`, `_contsub_starless` versions. Runs after stacking by default when a pair exists (`continuum.after_stack`). | `processed/continuum/` |
| color | Colour JPEG(s) from the masters with [AutoIntegrate](https://github.com/jarmoruuth/AutoIntegrate) (ported from skyshare-auto-pipeline, [skystack/color.py](skystack/color.py)), one per combination (`--combo`, repeatable): SHO, Enhanced SHO (H at 80% in green for golden Hubble tones, then a little contrast and a saturation boost masked to the bright parts), HOS, HSO, OHS, HOO, RGB, LRGB, HaRGB, HaLRGB, HaOIII-RGB. Default `auto`: SHO or HOO, plus (Ha)(L)RGB. Before AutoIntegrate, copies of the inputs are autocropped to the area every channel covers (like WBPP) and gradient-corrected with the GraXpert process (`color_image.prepare`, `--no-autocrop`, `--gradient`); the masters are never cropped. HaRGB & co are made from the continuum-subtracted masters (made first if missing or out of date) as R + k·(H − med(H)); with `--no-continuum`, AutoIntegrate's own continuum subtraction is used. Uses one non-drizzled master per filter; BlurX/NoiseX inside AutoIntegrate when `color_image.use_rc_astro`, retried without them on failure. Install once with `python run_routine.py install-autointegrate` (pinned v1.87.4 into `third_party/`, not in git). | `processed/color/` |
| export | Zip of the masters (and `processed/`, `--processed`) plus an integration summary. Optionally adds the raw LIGHTs (`--raw-lights kept\|all`) and the master flats/darks that calibrated them (`--with-calibration`), and/or the raw flats/darks those masters were stacked from (`--calibration-frames`, in `frames/` next to their master under `calibration/`; include the masters too so the client can compare). Each new master records its frames in `<master>.sources.json`; older masters are matched by date and header, once. `--rejected` adds the frames rejected in triage to the kept ones (even if they couldn't be plate solved); `--separate-rejected` puts rejected frames (also those in `all`) under `rejected/raw_lights/` and `rejected/calibrated_lights/`. Names in the zip are kept clean (see [skystack/client_names.py](skystack/client_names.py)): masters `<target>_H_600s.fits`, lights `raw_lights/<filter>/<exposure>/<night>/`, flats `calibration/flats/<filter>/<date>_rot<angle>/`, darks `calibration/darks/<exposure>/<date>_<temp>_gain<g>/`. Exports over `client_export.warn_size_gb` (10 GB) ask first (`--yes-large` to skip). `run_routine.py clean-zips` (or the dashboard sidebar's **Old client zips**) removes client zips and their thumbnails older than `client_export.cleanup.max_age_days` (10; the sidebar can set another number, and go back to the default) to the Recycle Bin (`--dry-run` to list them); nothing checks CLIENT DATA on its own (the sidebar's **Check CLIENT DATA** / **Refresh**). Every export writes a log of exactly what it held (settings, masters, each file and where it came from, and the command that makes it again) to `<data_root>/LOGS/client_exports/`, outside Dropbox; `run_routine.py export-logs` lists them and `export --like <log>` (or **Recreate** under Client export) makes that export again. The clean tool removes logs `cleanup.log_max_age_days` (180) after their zip was deleted or replaced. `add-processed` adds the processed masters to an existing zip. | `client_export.output_dir/<target>/` |

**From the dashboard** (`streamlit run skystack_ui.py`): pick a target to see its counts (lights,
calibrated, measured, registered, kept, yield, masters) and its latest job with a live log and a
Cancel button. Its tabs:

- **Run pipeline**: the 10 steps above; **Run** starts them as a background job ([skystack/jobs.py](skystack/jobs.py)).
  With *Review here*, the triage tool pops up in its own window when the frames are ready.
- **Triage**: the steps after triage (8–13, each adjustable: stacking, post-processing, continuum, colour,
  ACP, export) for triages started there; the automatic triage (its last result per filter, and a button
  to run it); and the triage tool on frames that are already registered (waiting ones, or all of them
  to redo a triage, WBPP group folders included), send pages to reviewers, and apply their decision files.
- **Masters & export**: the masters and corrected masters, post-processing, continuum subtraction and colour images (settings in collapsed panels), the client zip, and adding
  corrected masters to the last zip.
- **Details**: the target's folders, its WORK folder (size, **Clean WORK folder**), client or not (move
  between Data and Client Data), the stack logs of the current masters (with each one's pixel rejection),
  the PixInsight logs of the stacks (view, download, delete), and the target's state file.

**Satellite trails** ([skystack/trails.py](skystack/trails.py)): before stacking, each kept frame is searched for
straight trails -- also ones too faint for pixel rejection (below the noise per pixel, but plain along their
length) -- and stacked from a copy in `WORK/trails/` with the trail and its edges set to 0 (black). The
integration leaves 0 out (range rejection), and ImageIntegration writes that into the drizzle data, so drizzled
masters are clean too. Frames without a trail are stacked as they are; the registered frames are never changed.
A trail found along at least half the frame (`full_length`) is masked from edge to edge: satellites cross the
whole field, and stretches too faint to follow are still in the stack. A flashing (tumbling) satellite --
short bright dashes along one line -- is found from its dashes together. **Save an image of the trails**
(`stacking.trail_masking.image`, `--trail-image`) saves each stack's frames with a trail, the masked band
between two red lines, beside its stack log (`LOGS/stacks/*.trails.jpg`); Details shows them, and can make one
for a stack made without it while its frames are still in WORK/.
Results are cached per frame. On by default (`stacking.trail_masking`, **Mask satellite trails** in Run
pipeline, `--no-trail-masking`); each stack log lists the trails masked per frame.

Each stack keeps PixInsight's console output in `LOGS/stacks/<when>_<group>.pixinsight.log` (rejection
counts, weights, warnings), and each master XISF keeps ImageIntegration's low and high rejection maps as its
2nd and 3rd images, as WBPP does (`stacking.rejection_maps`). Readers take the first image; FITS exports
leave the maps out.

Jobs keep running if the page is closed. Status and logs live in `pipeline_jobs/`, and only one job runs
at a time because all PixInsight work shares one set of control files.

Settings live under `registered_output_dir`, `measurement`, `platesolve`, `registration`,
`remote_triage`, `stacking`, `postprocess`, `continuum`, `color_image` and `client_export` in [config.yaml](config.yaml).

## Delivering to the SkyShare site

`python run_routine.py deliver-to-site "M 31 [1a2b3c4d] for First Last"` sends the target's last client zip and
the night's summary (kept, rejected, exposure and integration per filter) to the SkyShare site
([skystack/site_delivery.py](skystack/site_delivery.py)). It runs only by hand and changes nothing in the pipeline.
Closing the delivery shows the files to the client and marks the night delivered, so it asks first (`--yes` to skip).

- Set the key in the `OPS_KEY_SKYSTACK` environment variable (never in config.yaml). The site is
  `site_delivery.base_url`, or the `SITE_BASE_URL` environment variable.
- The session code is read from the target's name (`M 31 [1a2b3c4d]`, with or without ` for First Last`); `--code 1a2b3c4d` gives it for a target named otherwise.
- `--dry-run` shows what would be sent, without any network call. `--zip` sends another zip, `--replace` replaces
  what the client already has, `--notes` adds a note.
- `--prepare` sends everything but doesn't close: the client sees nothing and gets no e-mail until the delivery is
  validated in the site's admin (`prepare_on_site`, which "Full automatique" uses).
- The preview JPEG next to the zip is sent too, reduced to 2000 px. If it can't be, the delivery goes on without it.
- **From another machine** (one with only the Dropbox CLIENT DATA): `export` writes `night_summary.json` next to the
  zip, with the summary, the session code (`export --code 1a2b3c4d` if it isn't in the target's name), and the names
  of the zip and its JPEG. When that file is there, deliver-to-site uses it instead of the local data. On that
  machine, point `client_export.output_dir` at its CLIENT DATA folder (or pass `--zip`). A zip that isn't fully
  synced is refused.
- After a cut, run the same command again: it carries on from the last part sent (progress is in
  `<data_root>/LOGS/site_deliveries/`; or `pipeline_jobs/site_deliveries/` without the data; don't delete it while a delivery is open).

## Folder layout

With `data_root` set in config.yaml ([skystack/layout.py](skystack/layout.py)):

```
<data_root>/
  Calibration/  FLAT/  DARK/  BIAS/  MASTERS/{FLAT,DARK,BIAS}/
  Data/<target>/          SkyShare's own targets
  Client Data/<target>/   client targets (being here is what makes a target a client's)
     LIGHT/<session>/  CALIBRATED/  REFERENCE/  TRIAGE/  MASTERS/  PROCESSED/  LOGS/  target.json
     WORK/  registered/  kept/  rejected/  ln/  drizzle/  color/   (+ WBPP's master/, logs/)
```

- **WORK/** holds only what can be rebuilt from CALIBRATED/. `python run_routine.py clean-work -t <target>`
  (or *Clean WORK folder* in the Details tab) deletes it once the target is triaged and stacked.
- **LOGS/** keeps what can't be rebuilt: `decisions.json` (every frame's triage decision: kept or
  rejected, by eye or by a metric cut, who, when), `stacks/` (one log per master: reference, options,
  rejection, weighting, every frame), WBPP's logs in `wbpp/`, and the integration summary. Frames on
  record are never registered or triaged again as new. When a later stack needs kept frames that were
  cleaned up, it registers them again from CALIBRATED/ against the same reference (`restore-frames`
  does it on its own).
- **Client targets**: `move-target -t <target> --client` (or `--own`) moves the folder and rewrites the
  paths stored about it. `auto_transfer.py` puts new lights in `Client Data/<target>/LIGHT/` when the
  target is already there. A target named `<target> for <client>` (e.g. `M42 for Client 1`, how N.I.N.A.
  names client sessions) is always a client's: new ones go under `Client Data/`, it's exported after
  stacking, and it can't be converted to SkyShare's own without renaming it.
- **Clients** ([skystack/clients.py](skystack/clients.py)): client targets are grouped under their client in the
  dashboard's target list (👤, like projects), with a page listing the client's targets. A target named
  `<target> for <client>` is that client's; the owner sets the rest (Set client on a target, the Clients table
  under All targets, Rename client / Add targets on the client's page), kept in `<data_root>/clients.json`.
- **Renaming a target** (owner only; dashboard: Rename on the target, or `rename-target -t <target> --to <name>`;
  [skystack/rename_target.py](skystack/rename_target.py)) renames its folder and updates what records its name
  or paths: target state, triage pages and decisions, skystack.db, the regroup log, job history (queued jobs
  too), export logs and its client. The old name stays an alias in `<data_root>/target_aliases.json`, so lights
  N.I.N.A. still sends under it go to the renamed target. Its folder in the Dropbox CLIENT DATA isn't renamed.
- **Masters calibration can't use** (dashboard: Calibration page; [skystack/master_audit.py](skystack/master_audit.py)):
  master flats and darks calibration skips every time (no GAIN/OFFSET, no date, a flat with no FILTER, a dark
  with no EXPTIME), and `.fits` copies of `.xisf` masters (only `.xisf` is matched). **Check the master folders**
  lists them with why; the owner can remove the ones ticked (Recycle Bin, or permanently), logged in
  `<data_root>/LOGS/removed_masters.json`. A usable master is never removed. Client exports use the `.xisf`
  where an old calibration log names a removed `.fits` copy.
- **Flat batches too small to stack** (dashboard: Calibration page; [skystack/small_flats.py](skystack/small_flats.py)):
  a batch of raw flats (same night, filter, exposure, gain, offset and rotation) with fewer than `flat_min_frames`
  (5) isn't stacked, so it stays in `FLAT/` and the masters stage reports it every run. **Check the flats folder**
  lists them; the owner removes the ones ticked (Recycle Bin, or permanently; each batch is checked again, and
  emptied folders go too), logged in `<data_root>/LOGS/removed_flats.json`. Or `run_routine.py remove-small-flats
  [--dry-run] [--permanent] [--yes]`.
- **Darks for flats ("dark flats")** ([skystack/flat_darks.py](skystack/flat_darks.py)): take darks at the flats'
  exposure, gain and offset and send them as darks (`DARK/`; a `DARKFLAT/` folder goes there too). The masters
  stage stacks darks first; a short master dark (up to `flat_dark_max_exptime`, 30 s) with a flat batch's exposure
  (within 2%), gain and offset, within `flat_dark_search_days` (30; same set temperature first, then the closest)
  is subtracted from each flat before the batch is integrated. The master flat names it (`DARKFLAT` header keyword
  and its `.sources.json`). `flats_use_darks`: `auto` (when there's one, warn when not), `required` (flats without
  one wait, unstacked) or `off`. Flats whose median is under `flat_min_adu` (2000 ADU) have no light in them:
  they're moved to `EMPTY/` and no master is made.
  A target can have its own setting (dashboard: Details > **Dark flats for this target's master flats**: default,
  yes, or no, e.g. a client who asked for flats without darks; stored as `flats_use_darks` in its target.json).
  The shared master flats are made as the global setting says; a target that wants the other kind is calibrated
  with a variant made from the same raw flats, once, in `MASTERS/FLAT/WITH_DARK/` or `MASTERS/FLAT/NO_DARK/`
  (a variant with a dark is also made for a master flat stacked before its darks arrived). Changing a target's
  setting applies to lights calibrated from then on: recalibrate (Redo frames already done) to apply it to the rest.
- **Lights with no matching master dark** (`calibrate --no-dark-ok`, `run --no-dark-ok`; dashboard: the
  checkbox under Calibrate, or **Calibrate the N without a dark** under Details > Calibration log): calibrated
  with the flat only instead of skipped, and recorded in `CALIBRATED/calibration_no_dark.json`. Every stack made
  with them records which (`no_dark_frames` in the stack's result), and the target's page then opens with a
  warning that its stacks aren't properly calibrated (exports log it too). Each later Calibrate recalibrates
  them once a matching master dark is in the library, whether asked to skip darks or not; restack after.
- **Range low** (`stacking.range_low`, 0.000005): integration rejects pixels at or below it, the zeros outside a
  frame on the union canvas and in masked trails, so they don't skew Winsorized sigma clipping. Kept tiny: faint
  sky in calibrated lights sits near 1e-4.
- **Splitting and combining targets** (dashboard: Details > Split or combine; [skystack/regroup.py](skystack/regroup.py)):
  - `list-framings -t <target>` groups the lights by pointing and angle (a meridian flip counts as the same framing).
  - `split-target -t <target> --into <name> --framing 2` (or `--session <folder>`) moves frames, with their
    calibrated files, triage decisions and measurements, to a target of their own. Their registered files
    are set aside in `WORK/regrouped/<operation>/`.
  - In the dashboard, split by **Nights (sessions)** (e.g. a night shot with other settings, to stack on its
    own; the list shows each night's exposure, gain, offset, binning, set temperature and rotation) or by
    **Framing**. The new name defaults to `<target> 1` (the first number free); a client target's split-off
    frames stay that client's (`M33 for Jesse Fowl 1` is Jesse Fowl's).
  - `combine-targets -t <source> --into <target>` joins one target's frames to another's. A client's frames
    are copied by default (`--mode copy`), so the client's target stays as it is; combining again copies only
    the new frames. Moving every frame of our own target puts the rest of its folder in `Regrouped/`.
  - Every operation is logged in `<data_root>/regroup_log.json` before anything moves. To see the log, run
    `list-regroups -t <target>`; to undo one, run `undo-regroup -t <target> --op <id>`, which puts the frames
    back (also calibrated copies made since) or deletes the copies.
  - The masters already stacked aren't changed: stack both targets again.
- **WBPP**: point WBPP's output directory at `Data/<target>/WORK`. Its `master/` and `logs/` are
  picked up there, and moved into MASTERS/ and LOGS/wbpp/ before WORK is cleaned.

**Moving from the older layout** (`LIGHT/`, `CALIBRATED/`, `REGISTERED/`, `FLAT/`, ... under one root):
`python run_routine.py migrate-layout` shows what would move; `--apply` renames the folders in place
(same drive, so seconds), rewrites the stored paths (target states, triage manifests, calibration
logs, the triage server's sessions, `skystack.db`) and sets `data_root`; `--undo` reverses it from
`<root>/layout_migration.json`. It refuses to run while a job is running; restart the server after.
Clients listed in `client_export.client_targets` go to Client Data/; unrecognised files in a
target's REGISTERED folder go to its `OTHER/` folder (never into WORK/).

## Restarting the server from the dashboard

Sidebar > **Server** > **Restart server** restarts `skystack_server.py` (dashboard and web triage server) so
code changes take effect; running jobs carry on. Optional password, none by default: set, change or remove it
in the same panel, which only shows those fields on the server PC (no current password needed there; other
devices can't change it). Other devices must enter it to restart. It's stored as a salted hash in
`skystack_admin.json` (not in git). Only works when SkyStack was started with `python skystack_server.py`.

After a restart the page that asked for it reloads itself; every other open dashboard page (other devices and
tabs) is prompted to reload ([skystack/restart_notice.py](skystack/restart_notice.py)).

### Testing a branch (the Test page)

The **Test** page (owner only; the restart password is asked of other devices) runs the server on another git
branch, e.g. a feature branch before it's merged into main: pick it, then **Switch to … and restart**. It lists
the branches on this PC and on GitHub (**Check GitHub for branches** fetches new ones), how far each is from
main, and whether it has the Test page. The same button updates the current branch when GitHub has new commits
for it. A running job must finish first. Uncommitted changes go along to the other branch, or stop the switch
where they'd clash with it; the branch's own `config.yaml` applies while it runs.

The old server process does the switch ([skystack/branches.py](skystack/branches.py)): `git switch`, a
fast-forward from GitHub, a check that the branch's dashboard renders, then a restart. If the check fails or the
new server doesn't come up within 2 minutes, it switches back and restarts on the previous branch. The page
shows the last switch and its log (`pipeline_jobs/branch_switch.json`). A branch made before the Test page
existed can't switch back from the dashboard: on this PC, `git switch main`, then **Restart server**.

## Remote access (collaborators over Tailscale)

**Sign-in.** Everyone except the server PC itself signs in with a SkyStack account (dashboard > **Users**, on the
server PC: create accounts, set owner/collaborator and auto-run, reset passwords, sign devices out). A device that
signed in is remembered by its address (its Tailscale IP through `tailscale serve`) for `remote_access.remember_days`
(90) after its last visit; one account can be signed in on several devices, and each signs out on its own (sidebar >
Account). If a remembered address shows up with a different Tailscale login, it must sign in again. Web triage links
work on signed-in devices. Accounts are kept in `skystack_users.json` (salted password hashes; not in git). The
`owners` / `collaborators` lists below predate accounts: create an account for each.


`python skystack_server.py` runs the dashboard for collaborators, with the triage tool in their own
browser. It starts, all on `127.0.0.1` only:

- the dashboard (port 8501)
- the web triage server (port 8502)
- the job queue

[Tailscale](https://tailscale.com) publishes these on your tailnet and tells the app who each visitor
is, so there are no passwords. Settings are under `remote_access` in [config.yaml](config.yaml)
([skystack/remote_access.py](skystack/remote_access.py)).

| Who | Can | Jobs |
|---|---|---|
| You on this PC (`http://localhost:8501`), or a login in `owners` | everything, any time | start at once (or queue behind a running one) |
| A login in `collaborators` | the full dashboard, only inside `windows` (default 22:00–07:00) | queue; start only inside a window; with `auto_run: false` they wait for your **Approve** (sidebar) |
| Anyone else | nothing | — |

From the sidebar you can open or close access by hand ("open now for 2 hours"), and approve, reject or
cancel requests. **Review in your browser** (Triage tab) builds the triage page and lists a link under
*Open reviews*. *Finish review* there queues the rest (stack → [post-process] → [export]) as that
person's request. No job waits while a review is open.

Setup, once:

1. Install Tailscale on this PC, and have collaborators join your tailnet (or
   [share this machine](https://tailscale.com/kb/1084/sharing) with them).
2. In `config.yaml`, set `remote_access.enabled: true`, your own login under `owners`, and each
   collaborator under `collaborators`, e.g. `pal@example.com: {auto_run: false}`.
3. Publish the two servers on the tailnet (HTTPS, tailnet only, not the public internet):
   ```sh
   tailscale serve --bg http://127.0.0.1:8501
   tailscale serve --bg --set-path /triage http://127.0.0.1:8502/triage
   ```
   or set `manage_tailscale_serve: true` to have `skystack_server.py` publish them only while access is
   open. Owners connecting remotely are then limited to the window too.
4. Run `python skystack_server.py` from your logged-in session: a Task Scheduler task *At log on*, not a
   Windows service, because PixInsight needs the desktop. Keep the PC from sleeping during the window.
   Collaborators open `https://<this-pc>.<tailnet>.ts.net/`.

**Trying a collaborator's view from this PC** (no Tailscale or second device needed): add a test login
under `collaborators` (e.g. `test@example.com: {auto_run: false}`), start `python skystack_server.py`, and
open two tabs:

- `http://localhost:8501/`: you, the owner
- `http://localhost:8501/?as=test@example.com`: that collaborator

The collaborator tab shows a *Test mode* notice. It's refused outside the window: use the owner tab's
sidebar to open or close access. Its jobs wait for the owner tab's **Approve**, and its web reviews are
submitted as that login. `?as=` (or `skystack_server.py --act-as LOGIN` for every tab) only applies to
visits from this PC and only ever lowers access; it's ignored for anything coming through Tailscale.

Notes:

- Use `skystack_server.py` instead of `streamlit run skystack_ui.py` for remote use. A plain
  `streamlit run` listens on every network interface, and anyone reaching it through another address
  than localhost is refused.
- If you use PixInsight yourself while a collaborator's job runs, BlurXTerminator falls back to the CPU
  (see `pixinsight_gpu`). That's one more reason the window also limits when their jobs start.

## Requirements

- Python 3.8+
- Packages (example): astropy, numpy, matplotlib, pandas, pyyaml
Install with pip, e.g.:
```sh
pip install astropy xisf numpy matplotlib pandas pyyaml requests
```

## Usage
- Ensure config.yaml is configured for your environment (paths, PixInsight path, directories).
- Transfer files from Dropbox:
  ```
  python auto_transfer.py
  ```
- Create master flats/darks:
    ```
    python stack_darks.py   # first: stack_flats.py subtracts the short ones from the flats
    python stack_flats.py
    ```
    Masters are produced in the directories set by flat_master_output / dark_master_output in [config.yaml](config.yaml).
- Calibrate lights and generate summary plots:
    ```
    python calibrate_images.py
    ```
    or call `plot_summary()` directly on an existing calibration log JSON found in each calibrated target folder.


## Notes & pointers
- PixInsight execution: the wrapper writes JSON into C:/Temp/PixStack and runs PixInsight with `--run` pointing to the JS scripts. Verify the PixInsight executable path in [config.yaml](config.yaml) and/or `astro_utils.pixinsight_cli.PIXINSIGHT_PATH`.
- The JS scripts read JSON files generated by the Python wrappers: `input_files.json` and `params.json` in `C:/Temp/PixStack`.
Logging: scripts use Python logging; change `log_level` in `config.yaml`.
If you need to adapt grouping/metadata logic, see `astro_utils.fits_helpers.read_fits_header_info` and `stack_calibration_frames.stack`.



# Future steps

We plan to incorporate a science pipeline that will likely follow this diagram:

```mermaid
     flowchart LR
    A["SkyShare Night Session"]

    A --> B["Session metadata"]
    A --> C["FITS images"]

    subgraph P["PRE-PROCESSING"]
        direction LR
        P1["Triage / QC"] --> P2["Calibrate"] --> P3["ASTAP / WCS"]
    end

    B --> P1
    C --> P1

    subgraph S["SCIENCE PROCESSING"]
        direction LR
        S1["Photometry"]
        S2["Moving Objects"]
        S3["Transients"]
    end

    P3 --> S1
    P3 --> S2
    P3 --> S3

    subgraph R["RESULTS"]
        direction LR
        R1["Results Database"] --> R2["Night Report"]
        R1 --> R3["Candidate Objects"]
    end

    S1 --> R1
    S2 --> R1
    S3 --> R1
```