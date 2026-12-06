# hawedit — Kurdish Video Repurposing System

Central Kurdish / Sorani (`ckb`, Arabic script). Built against `BLUEPRINT.md` v1.1 (frozen).

## What this is today

**This is a fully composed, rigorously tested pipeline, not a production-proven product.** The
runner wires canonical OmniASR, real confidence/disagreement routing to the rzgar Sorani
validator, Qwen retrieval/reranking, survivor-only VideoChat3, multimodal
Gemini judging, TimeLens grounding, automatic sentence selection and face-aware reframing. A
production claim still needs external weights, an authorized cloud route and real
human-labelled Sorani/editorial sets; this repository does not fabricate those results.
Stage 1 is runnable through `--omni-asr`; on Windows the runner automatically uses the WSL2
bridge because Meta's fairseq2 native extension has no Windows wheel. The complete LLM + CTC +
validator path has run on both RTX 3090 Ti GPUs; that execution is not a measured Sorani
benchmark until a labelled Sorani corpus exists.
`--omni-asr-adapter <PEFT bundle>` runs a **fine-tuned** decoder — base plus LoRA — and the
adapter's digest is recorded in `AsrProvenance.adapter`, so an adapted transcript is never
reused by, or mistaken for, a stock one. Only the decoder is adapted: CTC-3B and every word
timing are unchanged, per Kurdish invariant #5. An adapter has no §7 row until its licence is
recorded (`BLOCKED.md` #21).

```bash
.venv/bin/python -m hawedit.pipeline VIDEO.mp4 --work-dir work
```

Run bare, it does Stage 0 on real media, exits non-zero, and prints every stage it could not
run with the blocker named. Nothing is skipped quietly.

```bash
.venv/bin/python -m hawedit.credentials                    # store a Gemini key, once
.venv/bin/python -m hawedit.pipeline VIDEO.mp4 --work-dir work \
  --transcript t.json --gemini --sentences 0,1 --qc-pass
```

The autonomous local/cloud route is explicit:

```bash
.venv/bin/python -m hawedit.pipeline VIDEO.mp4 --work-dir work \
  --omni-asr --visual --gemini --auto-select --timelens --face-reframe --qc-pass
```

For confidential material, replace `--gemini` with `--vertex-project PROJECT`, configure ADC,
and supply `--confidential --zero-data-retention --zdr-confirmed-by NAME`.

| §3 Stage | State | What is missing |
|---|---|---|
| 0 · Ingest | **partial** | Audio/proxy/cuts/VAD run. A strict injected exclusive-diarization seam now preserves base ingest on model refusal and feeds measured turns to Stage 5; the production Community-1 adapter and bytes remain gated (`BLOCKED.md` #4). |
| 1 · Speech | **runs** | `--omni-asr` runs official OmniASR LLM/CTC in parallel, decodes the CTC hypothesis, routes the bottom confidence quartile and material disagreement to rzgar, and CTC-realigns validator corrections. A source-bound 38.56-minute Sorani run published 5,897 timed words while retaining canonical segments for two explicitly rejected corrections; labelled Sorani accuracy remains external. |
| 2 · Index | **wired** | `--visual` extracts each scene once, embeds all windows, retrieves top 50, reranks all hits and retains 5–10. Media with fewer scenes than the survivor count is **refused**, not silently shortened — measured on the 3-scene fixture, `evidence/unlisted-modules.md`. |
| 3 · Discovery | **wired** | Path A and composed Path B union without promoting non-survivor scenes; `--auto-select` anchors complete contiguous sentences. |
| 4 · Editorial judge | **wired** | Requests carry actual source JPEG bytes. Developer API handles non-confidential work; Vertex uses ADC bearer auth and an attributed ZDR gate. Credentials/billing remain external. |
| 5 · Boundary fusion | **wired** | `--timelens` fuses only relevant media-clock intervals; an enabled validated diarizer additionally supplies only the turns containing the selected anchor edges. |
| 6 · Render | **wired, production speaker adapter pending** | `--face-reframe` tracks a dominant continuous face. The runner also has a strict injected active-speaker seam: only validated focus points matching measured overlapping diarization turns may produce `speaker_face` / `SPEAKER_TRACKED`; explicit ambiguity falls back, while invalid or failed association refuses. No production associator, CLI flag, or accuracy claim exists yet (`BLOCKED.md` #1 and #4). |

"Runs" means: on real media, in a test, in the gate. Nothing here is marked done because it
compiles. `PROGRESS.md` carries the per-task evidence and `BLOCKED.md` carries what needs Hawa.

A successful delivery is one directory named for the clip, containing exactly ASS, MP4, SRT,
EDL and editing JSON. The runner builds all five in a hidden sibling directory and publishes
the directory only after the complete set is non-empty and flushed. If render or sidecar work
fails, no partial delivery becomes public; an existing bundle is write-once and wins unchanged.

| File | What it is |
|---|---|
| `BLUEPRINT.md` | The frozen source of truth. Not edited by implementation work. |
| `PROGRESS.md` | Milestone/task ledger generated from §9, with evidence per task. |
| `DECISIONS.md` | Append-only: every deviation and judgment call, with its measurement. |
| `BLOCKED.md` | What needs Hawa. The only legitimate reason to stop the loop. |

## Setup

One command, from a fresh clone to a green gate:

```bash
cd hawedit
bash scripts/setup.sh
```

It creates the venv, installs the dev and §3 Stage 0 media dependencies (CPU torch — §6 puts
Stage 0 on CPU by design), verifies or fetches an ffmpeg whose libass has HarfBuzz, reports §7
model readiness, and finishes by running the gate. If it exits 0 the checkout is genuinely
ready, and the last thing it prints is the interpreter path for *this* machine.

HawEdit supports Python 3.11 and 3.12. Python 3.13 is refused rather than advertised: the pinned
base dependency graph has no complete 3.13 distribution set, and the official OmniASR stack also
caps at 3.12. Setup validates both the selected base interpreter and an existing `.venv`.

> **Windows.** hawapc01 is a Windows box, so every `.venv/bin/python` below is
> `.venv/Scripts/python.exe` there. `setup.sh` and `verify.sh` detect the layout themselves;
> only the commands quoted in this file are written one way. An ffmpeg on `PATH` with libass,
> HarfBuzz and FriBidi is accepted as-is — `winget install Gyan.FFmpeg` (the *full* build)
> supplies one, and `fetch-ffmpeg.sh` verifies it rather than downloading a Linux binary over it.

Canonical OmniASR needs a one-time WSL2 runtime setup on Windows (the official native loader is
Linux/macOS only):

```powershell
powershell -ExecutionPolicy Bypass -File scripts/setup-wsl-asr.ps1
# When the default LocalAppData volume is unsuitable:
powershell -ExecutionPolicy Bypass -File scripts/setup-wsl-asr.ps1 -RuntimeRoot D:\HawEdit-runtime\wsl-asr
```

That creates a source-fingerprinted runtime below `%LOCALAPPDATA%\HawEdit\wsl-asr`, using Python
3.12, matched Torch/torchaudio 2.8, official OmniASR 0.2.0, fairseq2 0.6 and Qwen-ASR 0.0.6.
Before importing either model stack it downloads and SHA-256-verifies the exact 43.5 GB
LLM-7B/CTC-3B/tokenizer set; every worker hashes those bytes and the installed official card again
before model construction. Rerunning setup revalidates or repairs missing assets instead of
trusting an old `.ready` marker. It then imports both stacks and probes both CUDA GPUs. The host
runner still owns Stage 0, cuts every VAD-bounded WAV
locally, invokes one WSL worker so both models load once, then validates the returned immutable
transcript. An installed wheel exposes the same operation as `hawedit-asr-setup`, including
`--runtime-root D:\HawEdit-runtime\wsl-asr`. Override the distribution with
`-Distribution Ubuntu`. An explicit runtime-root argument takes precedence over
`HAWEDIT_WSL_RUNTIME`; setup, the Stage 1 worker and the live VEX gate share that same absolute,
non-empty host-path contract. Advanced deployments can also set `HAWEDIT_WSL_PYTHON` and
`HAWEDIT_WSL_SOURCE` explicitly.

The WSL receipt also owns the exact checkpoint source/revision/integrity manifests used by the
validator; it does not resolve trust metadata from mutable weight storage. Reprovisioning stages a
new generation without invalidating a prior valid receipt, and the WSL result crosses through a
random no-follow, single-link, descriptor-bound host file. See
`evidence/wsl-runtime-receipt.md`.

The media extra is not optional here even though `pyproject.toml` marks it optional: without
it the Stage 0 tests *skip*, and a skipped test is the quiet green this project is written
against. That is also why setup ends with the gate rather than with an install.

<details><summary>Doing it by hand</summary>

```bash
python3 -m venv .venv
.venv/bin/pip install --extra-index-url https://download.pytorch.org/whl/cpu -e '.[dev,media]'
bash scripts/fetch-ffmpeg.sh     # ~142 MB, lands in .ffmpeg/ (git-ignored)
bash scripts/verify.sh
```

`fetch-ffmpeg.sh` addresses an immutable upstream commit, verifies the Git-LFS SHA-256 before
unpacking, then verifies the RTL stack and refuses a build that cannot shape Arabic script.
`verify.sh` discovers the binary automatically; without it §4.3.6's golden render — the only
real safeguard on Kurdish invariant #4 — skips.

</details>

## Reproducible release

Release from a clean, committed checkout with one command:

```bash
hawedit-release --project-root . --gate-run-id GITHUB_ACTIONS_RUN_ID
```

The run id is explicit: the command queries GitHub and requires the official repository's
`.github/workflows/gate.yml` **push** run on `main` for the exact clean `HEAD`. The run, its single
`gate` job and every mandatory install/gate/real-media/evidence step must be completed and
successful. A feature-branch, pull-request, manual, fork, queued, failed, wrong-SHA or incomplete
run is refused; network/API failure is also a refusal. Set `GITHUB_TOKEN` when unauthenticated API
limits are insufficient. Redirects are rejected before following so that token is never forwarded
to another host. The accepted run and job are written into schema-5 provenance.

Only then does the command derive `SOURCE_DATE_EPOCH` from `HEAD`, create a private temporary
builder from the exact Pip and Setuptools wheels hash-locked in
`requirements/release-build.txt`, export the verified Git object twice with replacement refs
disabled, and build each wheel from its own pristine source directory. It requires identical
filenames and SHA-256 digests, checks the archive for the Kurdish font/licence and model
source/revision manifests, and requires one distribution name/version across the archived
`pyproject.toml`, wheel filename and the wheel's single METADATA record, then atomically publishes a
write-once directory under `dist/`. That directory contains the wheel, `SHA256SUMS`,
`release-provenance.json`, and deterministic SPDX 2.3 JSON. The SBOM binds the exact wheel and
bundled Noto font hashes and records every base/optional dependency declared by the wheel; it
marks unbundled requirements unresolved instead of borrowing versions from the build machine.
Provenance records that distribution identity, the measured Python, build frontend/backend and
build-lock digest.
`SHA256SUMS` covers all three metadata/artifact payloads. A dirty checkout, unpinned or drifting
gate mismatch, builder drift, hash mismatch, non-reproducible build, missing runtime file, corrupt
wheel, or existing release directory is refused.

On the default branch, `.github/workflows/release.yml` consumes only a successful official
`gate` **push** run on `main`, checks out that run's exact SHA, invokes the same fail-closed release
verifier in a read-only job, then requires fresh no-checkout Python 3.11 and 3.12 runners to install
the exact wheel, run `pip check`, resolve installed package data and start all fifteen CLIs. Only
after
both pass does it transfer the four explicit payloads to a fresh runner. Only that isolated job has
OIDC/attestation authority; it refuses any extra, nested,
linked, malformed or digest-mismatched entry, independently requires the wheel to identify the
`hawedit` distribution with the same filename/METADATA version, and binds schema-5 provenance to
that identity and the triggering run
before attesting and uploading the same explicit four-file set. The workflow actions are
full-commit pinned and neither job has repository-content write permission. Verify a downloaded
run artifact rather than trusting its filename. If `main` advances before an older gate is
promoted, the workflow refuses that stale run so GitHub's OIDC/SLSA commit claim cannot name newer
source than the bytes being attested.

Public releases add one deliberate promotion input. A strict `vMAJOR.MINOR.PATCH` tag derived from
the wheel version must already point to the exact accepted main SHA. With no tag, the workflow
keeps the attested Actions artifact and publishes nothing. After all acceptance gates pass, create
the exact tag; if the release workflow already completed, rerun that same immutable event with
`gh run rerun RELEASE_RUN_ID`. A fresh no-checkout job re-verifies the four attestations, creates a
draft, downloads and byte-compares its exact assets, and only then publishes. Repository-level
**immutable releases** are enabled, and the workflow refuses a published result unless GitHub
reports it immutable. Operators must never move, delete, or reuse a production tag. Rollback is a
new patch version, never a rewritten release. See `evidence/versioned-immutable-release.md`.

Before creating that tag, produce the owner handoff from the downloaded four-file Actions artifact:

```bash
hawedit-release-approval prepare \
  --project-root . \
  --release-dir PATH/TO/DOWNLOADED/hawedit-release-SHA \
  --output-dir PATH/TO/release-owner-packet \
  --release-run-id RELEASE_WORKFLOW_RUN_ID
```

The command independently rechecks the clean protected-main SHA, schema-5 provenance, exact bundle
digests, all five hosted release jobs and the strict `gh attestation verify` policy. It emits a
write-once packet whose owner, action, timestamp, rationale and four risk acknowledgements are all
unset. The owner reviews and fills a separate copy, signs its canonical bytes with OpenSSH namespace
`hawedit-release-approval`, and passes that copy, signature and an allowed-signers file to
`hawedit-release-approval verify`. Verification reopens every artifact and packet byte. A valid
approval returns the exact fetch/check/tag/push commands as JSON; a rejection returns no commands.
Neither operation creates a tag, pushes Git, publishes a release, or chooses for the owner.

Verify either the Actions artifact or downloaded GitHub Release assets with the exact signer
policy:

```bash
cd PATH/TO/DOWNLOADED/hawedit-release-SHA
sha256sum --check SHA256SUMS
EXPECTED_SHA=THE_EXACT_40_HEX_SHA_IN_THE_ARTIFACT_NAME
for file in *; do
  gh attestation verify "$file" \
    --repo HawzhinBlanca/HawEdit \
    --signer-workflow HawzhinBlanca/HawEdit/.github/workflows/release.yml \
    --source-ref refs/heads/main \
    --source-digest "$EXPECTED_SHA" \
    --signer-digest "$EXPECTED_SHA" \
    --deny-self-hosted-runners
done
```

This proves repeatable source-to-wheel bytes and defines a keyless publisher-identity check. The
hosted workflow still needs one post-merge protected-`main` run before the Python 3.12 prerequisite,
installed-wheel matrix, attestation path, and versioned immutable publication have live evidence;
a feature branch cannot supply it. The policy and automation exist, but no production tag or
release is created before that acceptance. Separately, OmniASR's
package-managed assets and the project-managed Hugging Face snapshots have application-owned byte
identities and pre-load verification; those runtime proofs are not implied by a green wheel. See
`evidence/release-attestation.md` and `evidence/versioned-immutable-release.md`.

## Models and weights

Check what this machine has:

```bash
.venv/bin/python -m hawedit.models      # §7 component readiness
```

Fetch what it does not:

```bash
# Source checkout; use .model-fetch/Scripts/python.exe on Windows Git Bash.
python -m venv .model-fetch
bash scripts/install-host.sh .model-fetch/bin/python models
PY=.model-fetch/bin/python bash scripts/fetch-models.sh
```

The wheel-installed fetcher is driven by the §7 registry, so it cannot download a model the blueprint
excludes and refuses a NonCommercial licence before any bytes move. Needs
`huggingface.co` reachable, `HF_TOKEN` for the gated Community-1 repo, and ~50 GB free.
Four wheel-packaged `models` locks cover Linux/Windows on Python 3.11/3.12 with one exact wheel
hash per dependency. The dedicated environment above uses the matching lock; the command then
audits every locked transitive before importing `huggingface-hub==0.36.2`. It never installs or
upgrades packages from inside an operator command. The checkout shell file is only a launcher for
the wheel's Python transaction.

For a wheel-only install, install the local wheel without dependencies, ask that wheel for its
target lock, then install/audit the lock explicitly (set `PY=.model-fetch/Scripts/python.exe` on
Windows Git Bash):

```bash
python -m venv .model-fetch
PY=.model-fetch/bin/python
"$PY" -m pip install --no-index --no-deps /path/to/hawedit-0.1.0-py3-none-any.whl
LOCK="$("$PY" -I -m hawedit.environment --show-lock models)"
"$PY" -m pip install --require-hashes --only-binary=:all: -r "$LOCK"
"$PY" -m pip check
"$PY" -I -m hawedit.environment --extra models --lock "$LOCK"
"$PY" -m hawedit.model_fetch             # use --status for readiness only
```
It plans from verified status rather than directory existence, resumes each pinned revision in a
private sibling, exact-verifies it, and atomically publishes under a writer lock. Existing resume
trees are recursively checked for owner, private mode, regular single-link members and
reparse/symlink objects **before** the Hub client can write through them. Fresh staging is created
under an unpredictable name and atomically published as the revision-specific resume tree before
transfer. POSIX uses mode 0700; Windows creates a protected DACL granting only the current user,
SYSTEM and Administrators, and validates every inherited member ACL. A planted link or
`Everyone:F` volume cannot turn a failed download into an external-file write. The stable private
resume name survives Ctrl-C and hard process death without leaking an undiscoverable partial tree.
An empty, partial
or corrupt final directory is preserved and refused—move/quarantine it explicitly before retrying.
Any target failure makes the command exit nonzero after the full status report. Use only the same
override the runtime reads:

```bash
HAWEDIT_MODELS_DIR=/absolute/model/root "$PY" -m hawedit.model_fetch
```

The two Qwen checkpoint names are resolved in tracked `models/sources.json`; the fetcher never
guesses a repository id. OmniASR is deliberately absent from that file: the pinned official
`omnilingual-asr` package ships the `_v2` model cards and owns their Meta transport URLs, while
HawEdit's packaged `omni_assets.py` owns exact URL/cache-key/size/SHA-256 identities, freezes card
overrides, verifies the effective cards and holds the verified descriptors through both real model
loads. Empty cache paths and altered bytes are refused before any load. Downloading
similarly named Hub repositories into `models/` would provision weights the runtime never reads.
Project-managed Qwen/VideoChat/TimeLens and Qwen-ASR loads hold a shared checkpoint binding from
exact verification through config/recipe parsing and every `from_pretrained` reopen; constructors
cannot cache unverified prompts, pooling rules or score-token ids. A custom model root stores only
checkpoint bytes—trusted source/revision/integrity metadata remains checkout/installed—and final
publication uses native no-replace rename. The Windows producer also keeps a host lease across the
complete WSL validator call because DrvFS does not make Windows and Linux advisory locks
interoperate. See
`evidence/checkpoint-provisioning.md` and `evidence/checkpoint-load-binding.md`.

Weights themselves never enter the repository: `models/*` and `.ffmpeg/` are git-ignored.

On Linux, install `.[asr]` for the official OmniASR + validator runtime. Keep it in a separate
environment from `.[gpu]`: fairseq2n requires Torch 2.8 while the visual checkpoint stack is
verified on Torch 2.13, so resolving both extras together is intentionally unsupported. On
Windows that isolation is automatic through WSL2; run `scripts/setup-wsl-asr.ps1`. Model loading
is lazy, so a missing package or checkpoint is reported without making basic ingest unusable.
Provisioning uses reviewed hashes for 137 runtime requirements plus four build requirements and
the readiness receipt rechecks the exact 140-distribution union. KenLM and Sox remain named source
builds: source archives are hashed, but compiler, system headers and produced native bytes are not
yet attested. `security/wsl-asr-vex.json` is a 30-day policy bound to those lock digests, the full
receipt and the three OmniASR assets. It does not call the runtime vulnerability-free: five Torch
families remain affected and CVE-2026-24747 is affected-but-mitigated. The policy parser ships in
the wheel. Protected-main run `31874928483` executed the live, hash-locked
`pip-audit==2.10.1` boundary on the dual-GPU WSL runner and uploaded its accepted evidence for
exact source `ef40ff7c`; the 30-day policy still expires on 2026-09-08 and must be renewed rather
than treated as a permanent clean bill of health.
The full canonical pair and rzgar routing have run on hawapc01, including through the real CLI.
The committed media fixture is synthetic Kurmanji, so this is execution evidence—not Sorani
accuracy evidence. See `evidence/m1-4-stage1-validator.md` and
`evidence/current-main-acceptance-2026-08-15.md`.

## GPU (§3 Stages 2, 3 Path B, 5)

Stage 0 runs on CPU by design (§6), so the ordinary setup remains CPU-only. The measured visual
host is narrower and fail-closed: Windows x86-64, CPython 3.11, two 24 GiB RTX 3090 Ti cards and
CUDA 13.0. Create a dedicated environment and install the exact 46-wheel graph rather than asking
pip to resolve a live CUDA stack:

```bash
PY311=/absolute/path/to/cpython-3.11/python.exe
"$PY311" -m venv .gpu
bash scripts/install-host.sh .gpu/Scripts/python.exe gpu
```

The installer uses `requirements/host-gpu-windows-py311.txt` with `--require-hashes` and
`--only-binary`, audits the exact inventory, runs `pip check`, imports the pinned Torch,
Torchvision and Torchaudio builds, and performs bfloat16 work on both cards. An installed wheel
contains the same authenticated lock; resolve it with `python -I -m hawedit.environment
--show-lock gpu`, install it in hash mode, then run `python -I -m hawedit.gpu_runtime`.

This qualifies dependency and hardware identity, not the application quality ceiling:
VideoChat3-4B still reads at most eight frames on one card while the frozen blueprint describes a
64-frame unit. See `evidence/gpu-dependency-lock.md`, `evidence/gpu-stack.md`, and
`BLOCKED.md` #17.

### Native Studio Dependencies (D-297, WIP)

The combined production dependency profile is Windows x86-64 / CPython 3.11
only. It includes media, CUDA visual tooling, model fetching, diarization, DBOS
and cloud transport in one authenticated 133-wheel graph:

```bash
PY311=/absolute/path/to/cpython-3.11/python.exe
"$PY311" -m venv .studio
bash scripts/install-host.sh .studio/Scripts/python.exe studio
```

Use a short environment path on Windows. A long redirected LocalAppData prefix
failed on Torch's bundled licence path; the fresh short user prefix installed
the unchanged graph successfully. Preserve failed environments for diagnosis.

The installer validates the local contract before network access, uses exact
wheel hashes without source builds, audits installed records and runs the GPU
probe. Other studio targets refuse. NumPy 2.2.2 satisfies the existing diarization
dependency floor; canonical WSL ASR pins are unchanged. An installed wheel also
ships this lock (`python -I -m hawedit.environment --show-lock studio`).

Installation is not a successful studio pipeline run. Checkpoint provisioning,
decoder availability, process-level telemetry controls, actual no-SDK imports,
current security review and protected worker adoption remain separate requirements.
Do not enable generation or infer editorial quality from dependency readiness.

## Gemini access (§3 Stage 4)

```bash
.venv/bin/python -m hawedit.credentials          # panel: paste a key, it verifies, it stores
.venv/bin/python -m hawedit.credentials --check  # status only; exits non-zero if unusable
```

Input is hidden and never echoed. The key is verified against Google before anything is
written — a revoked key looks exactly like a working one, so a regex would not help. It lands
in an owner-only user config file (`%APPDATA%/hawedit/credentials.env` on Windows,
`$XDG_CONFIG_HOME/hawedit/credentials.env` on Linux). Explicit alternate paths are still
refused unless Git ignores them.

Get a key at <https://aistudio.google.com/apikey>. There is deliberately no `--key` flag:
command-line arguments are visible in `ps` to everyone on the machine.

Once a key is stored, verify the real path end to end — this is the only thing in the project
that spends money, and it says how much before it does:

```bash
.venv/bin/python -m hawedit.smoke --video PATH_TO_A_VIDEO_OF_THE_SAMPLE  # ~$0.003
```

It runs §3 Stage 3 Path A over a built-in Sorani sample and §3 Stage 4 on the top candidate,
then prints the Kurdish title it got back. It checks what offline tests cannot: that
`gemini-2.5-pro` is enabled on your key's project, that the structured-output schema survives a
real response, and that the model actually answers in Kurdish.

`--video` is required, and no matching video ships in this repository. The built-in sample spans
13 seconds; the 4.162-second Kurdish fixture is a different recording and cannot supply honest
pixels for later candidate spans. Until a matching recording exists (`BLOCKED.md` #19), the live
check is not runnable as shipped. Missing or nonexistent video now returns exit 2 before the
confirmation prompt and before either billed Path A call.

**Before the first client job**, §3 Stage 3 requires a decision, not a setting: full-transcript
discovery sends 100% of every transcript to Google, and for COMMS and KAAE material paid-tier
Vertex with zero-data-retention is *mandatory, not advisory*. `--vertex-project` routes Path A
and Stage 4 through Vertex REST with ADC bearer credentials. Confidential uploads are still
refused unless ZDR is explicitly confirmed and attributed; code cannot verify a customer's
contractual retention configuration by itself.

Stage 4 samples up to 20 JPEG keyframes from the exact candidate span and sends those same image
parts to `countTokens` and `generateContent`. Textual SV6D remains supporting evidence; it no
longer masquerades as source pixels.

`hawedit-vertex-acceptance` is the confidential-route acceptance coordinator. Its preparation
phase performs no cloud request: it binds one authorised video, normalized transcript, candidate
slice, retained ZDR-policy digest, approved project/location, ADC identity, billing account and
owner token/cost ceilings, then emits an unsigned approval template. Execution requires the exact
OpenSSH-signed approval, revalidates all private bytes, refreshes ADC, mechanically checks the ADC
project plus live Cloud Billing and Vertex API state, removes its private extracted pixels, and
retains a durable no-replay receipt before the one non-retried paid generation attempt. The public
result contains hashes and numeric operational facts, never access tokens, billing-account names,
full transcript text, raw frame bytes, generated title/description/hashtags or retained policy
text. This code does not prove a customer's contractual ZDR assertion: a responsible human still
has to sign it, and no live Vertex acceptance has been run in this repository.

`hawedit-owner-decisions` prepares the six remaining owner choices (#9, #13, #14, #15, #18 and
#21) without silently choosing for Hawa. It authenticates the frozen blueprint, each exact blocker
section and the reviewed evidence behind each recommendation, then publishes deterministic pages,
a machine-readable manifest and a self-contained JSON template whose owner, timestamp, rationale
and selected option remain unset. Publication is write-once; changed or linked authority files are
refused.

## Benchmarks

`bench.py` remains the §8.1 ASR harness: normalized/spacing-free CER, named entities,
code-switching, alignment, RTF, VRAM and per-dialect coverage. A production run now requires a
content-bound acceptance manifest plus a human approval signed with OpenSSH's detached-signature
format. The guard re-hashes each audio item before and after every model measurement, and the
benchmark report records the manifest, approval, signature and allowed-signers SHA-256 identities.
Synthetic, interim, changed, linked, duplicate, path-escaping or declared training audio is refused.
`hawedit-editorial-bench` validates and scores a blind human regression manifest, requiring at
least 20 items, at least five per dialect, two named reviewers per item, exact candidate/span
equality and source media on disk. The separate `hawedit.editorial_acceptance` coordinator prepares
the larger §8.2 study: it deterministically selects 200–500 candidates, conceals incumbent/shadow
identity, freezes a dialect-balanced training/holdout split before labelling, and emits unsigned
review/adjudication templates. Preparation and evaluation require probeable video whose measured
duration matches the inventory; evaluation reopens the exact inventory and recomputes sampling,
blinding, split and media identities. Detached OpenSSH evidence must come from a coordinator, two
distinct reviewers and a separate adjudicator using four distinct signing keys. Training and
holdout labels/reports are published separately. Preparing a packet is not human acceptance.

```bash
python -m hawedit.corpus_acceptance prepare sorani-corpus.json \
  --audio-root /secure/audio --output-dir /secure/asr-acceptance \
  --dataset-owner "<owner>" --authorized-by "<signer identity>" \
  --licence "<licence>" --consent-basis "<recorded consent basis>" \
  --permitted-use "HawEdit internal model evaluation and acceptance" \
  --redistribution-forbidden --exclude-hashes /secure/training-audio.sha256
# Review and fill approval.template.json, then sign it exactly as INSTRUCTIONS.txt specifies.
hawedit-asr-bench sorani-corpus.json --audio-root /secure/audio \
  --acceptance-manifest /secure/asr-acceptance/corpus-acceptance.json \
  --approval /secure/approval.json --signature /secure/approval.json.sig \
  --allowed-signers /secure/allowed_signers --host hawapc01 \
  --accelerator "2x RTX 3090 Ti" --output asr-report.json
hawedit-editorial-bench editorial.json --media-root /secure/media --output report.json
python -m hawedit.editorial_acceptance prepare editorial-inventory.json \
  --media-root /secure/media --output-dir /secure/editorial-study --sample-size 200
# Complete and sign the generated coordinator/reviewer/adjudication documents as INSTRUCTIONS.txt
# specifies, then run `python -m hawedit.editorial_acceptance evaluate --help` for the exact inputs.
python -m hawedit.diarization_acceptance prepare diarization-reference.json \
  --media-root /secure/multispeaker-media --output-dir /secure/diarization-study
# Run pinned Community-1 and the non-routable 3.1 control after accepting both gated repositories;
# fill and sign the generated documents exactly as INSTRUCTIONS.txt specifies, then run
# `python -m hawedit.diarization_acceptance evaluate --help` for the bound evaluation inputs.
hawedit-owner-decisions prepare --project-root . \
  --output-dir /secure/hawedit-owner-decisions
# Read all six pages; filling the template is an owner decision, not automated acceptance.
hawedit-vertex-acceptance prepare --source-manifest /secure/vertex-source.json \
  --private-root /secure/vertex-client-inputs --output-dir /secure/vertex-approval
# Fill/sign the generated approval exactly as INSTRUCTIONS.txt specifies. `run --help` lists the
# bound execution inputs; it reserves one paid attempt and therefore is never run by setup or CI.
```

The private signing key, allowed-signers trust file, client audio, signed approval and training
hash inventory stay outside Git. The preparation command emits an unsigned template; it is not
approval and cannot make the blocked benchmark complete by itself.

No production benchmark number ships in this repository. The required client/archive Sorani
audio and 200–500 human-reviewed editorial candidates have not been supplied, so claiming a CER,
hook-quality win or cultural-fit score would be fabricated evidence.

## The gate

```bash
bash scripts/verify.sh          # lint + typecheck + format + tests — this decides DONE
bash scripts/verify.sh --fast   # lint + typecheck only, for editor feedback
bash scripts/build-wheel.sh     # the wheel, reproducibly, and its SHA-256
```

`build-wheel.sh` takes `SOURCE_DATE_EPOCH` from the commit's own author date, so the same commit
produces the same bytes on any machine on any day. Two builds of one tree used to differ (D-120),
which is why `AUDIT_REPORT.md` quoted a size and no digest; now the digest is printed and a test
holds both halves — two builds identical, every ZIP entry stamped with the commit rather than the
clock.

A task is DONE when this exits 0 **and** its evidence is recorded in `PROGRESS.md`. Nothing
is marked done by judgment.
Remote actions in the gate workflow are pinned to full commits; moving major-version tags are
rejected by the test suite (`evidence/ci-actions.md`).

The gate is deliberately hard to fool, because it is the only thing that decides DONE:

- **The interpreter is part of the evidence.** Only the path-identical Python inside this
  checkout's `.venv` is accepted; an arbitrary `PY` executable is refused before it runs. An
  isolated preflight binds the editable distribution to this checkout and checks the supported
  Python/project versions plus exact active requirements. A printed token is diagnostic, never an
  authentication mechanism (`evidence/environment-identity.md`).
- **Its steps are not configurable.** Setting `TEST_CMD`, `LINT_CMD` or either of the others
  is refused outright (exit 5) before anything runs. A blacklist of ways to run nothing can
  never be complete — `TEST_CMD="echo skipped"` walked past the old one — so the rule is
  inverted. Use `--fast` for a partial check; it cannot print the success line.
- **The exit code is not the evidence.** The report is. The gate deletes it, runs pytest
  under `--junitxml`, and then requires a fresh report with zero failures and at least
  `scripts/test-count.floor` tests **passed**. Passed, not collected: the two differ by
  exactly the skips, and a skip creeping into the suite is the case the floor exists to
  catch. That floor ratchets up on its own and never down, so a suite that shrinks has to
  shrink in a diff someone can see.
- **A nested invocation refuses its own test step** — it would otherwise recurse, and once
  did (D-005).

CI runs the same script on a clean runner (`.github/workflows/gate.yml`), fetches the FFmpeg
archive **at a pinned commit and verifies its SHA-256 before unzipping it** (D-121 — this line once
said "pinned" while the URL was a branch path), and fails if the §4.3 golden render or §3 Stage 0
tests *skip* rather than run. `gate` is a strict required status check on protected `main` and
is therefore a required status check on `main`;
force-pushes and deletions are disabled (`BLOCKED.md` #7 records the live setting).

## Module map

| Module | Blueprint | What it enforces |
|---|---|---|
| `registry.py` | §7 | The model allowlist, checked against §7 by parsing the blueprint. NC licences hard-rejected. |
| `normalize.py` | §4.1 | Sorani normalization: KLPT for four collisions, a dictionary-backed rule for conjunctive `و`. Failure mode #1 in §0. |
| `transcripts.py` | §4.1, §5 | The raw/norm artifact pair, exact source-media SHA-256 binding, and Kurdish invariants #1 and #3. |
| `alignment.py` | §4.2, §8.1 | Alignment accuracy. Kurdish invariant #5. |
| `metrics.py` | §8.1 | Normalized CER, spacing-free CER, named-entity error, code-switch error. |
| `corpus.py` | §8.1, §4.4 | The labelled set and its coverage grid — 3 dialects × 7 conditions. |
| `corpus_acceptance.py` | §8.1 | Canonical corpus/audio/reference hashes, rights and exclusion binding, detached human approval verification, and per-measurement byte guards for real AC-7 evidence. |
| `asr.py` | §8.1, §3 Stage 1 | Official LLM+CTC/Viterbi producer, decoded CTC disagreement, rzgar correction routing, RTF, VRAM and failure rate. Hardware is required. |
| `asr_completion.py` | §3 Stage 1, §8.1 | Validated single-beam natural-EOS admission before alignment, serialized observation and fail-stop cleanup. Completion is not native fidelity. D-281. |
| `qwen_completion.py` | §3 Stage 1, §8.1, D-324, WIP | Pinned genuine validator runtime/source/type admission and unchanged original-token natural-EOS observation before512-token cap; forced/custom stops, mutated configuration, unobserved or text-only generation refuse. Canonical/operation cache policy invalidates legacy evidence; not acoustic/native-editor fidelity or qualified security approval. |
| `asr_worker.py` | §3 Stage 1, §6 | Strict create-once Windows→WSL2 worker protocol for the official Linux runtime. |
| `asr_resume.py` | §3 Stage 1, §6 | Bound private/fsynced per-operation ASR recovery; separate draft, validator and alignment records, no completion or publication inference (D-284). |
| `asr_checkpoint.py` | §3 Stage 1, §6, D-329, WIP | Host-owned atomic operation/result checkpoints through strict 64KiB ordered frames; shared read-only inference, 16MiB private result ceiling. No endpoint authentication, producer admission or completed deliverable claim. |
| `wsl_setup.py` | §3 Stage 1, §6 | Wheel-safe, source-fingerprinted WSL2 runtime provisioning and CUDA probe. |
| `wsl_asr_locks.py` | §3 Stage 1, §6 | Hash-locked PyPI inputs and exact installed name/version identity for the isolated Linux/Python 3.12 ASR generation; D-293 isolates verified urllib3/Werkzeug security-patch wheels without changing model pins. Qualified security and neural compatibility remain separate; KenLM/Sox are disclosed native source builds, not binary reproducibility proof. |
| `wsl_audit_locks.py` | §6, §7 | Complete wheel hashes and installed identity for the isolated pip-audit 2.10.1 scanner used by the WSL ASR security gate. |
| `wsl_scanner_storage.py` | §6, §7 | Strict identity receipts and bounded descriptor-based cleanup for private temporary Linux scanner storage; not security admission. |
| `wsl_vex_gate.py` | §6, §7 | Live, source-bound WSL receipt and asset verification, hash-locked OSV scan, VEX evaluation, and write-once evidence publication. |
| `omni_assets.py` | §3 Stage 1, §7 | Exact OmniASR model/tokenizer/card identities, atomic verified provisioning, frozen card sources and pre-load byte enforcement. |
| `bench.py` | §8.1 | The benchmark run, the comparable report, and the canonical-model decision rule. |
| `editorial_bench.py` | §8.2 | A real-media, two-reviewer, dialect-balanced editorial regression manifest and judge-promotion report. |
| `editorial_acceptance.py` | §8.2 | Deterministic 200–500-item judge-label A/B preparation, signed review/adjudication import, content revalidation and training/holdout reports. Current sampler/distribution do not establish disjoint sealed release holdouts. Aggregate scoped/sustained intake records self-reported claims but cannot authorize acceptance, ratings or elapsed use. |
| `diarization.py` | §8.1, §3 Stages 0 and 5 | Production-exclusive DER, benchmark-only overlap-aware DER for the 3.1 control, boundary reconciliation, and anchor-edge-to-turn selection without nearest-turn invention. |
| `diarization_acceptance.py` | §8.1, §3 Stages 0 and 6 | Content-bound real multi-speaker references and media, exact Community-1/control receipts, signed rights/access/crop approval, raw DER/boundary/association/crop metrics, explicit fallbacks, attribution, and atomic write-once reports. |
| `pyannote_adapter.py` | §3 Stage 0, §7 | Concrete Community-1 `Diarizer`: explicitly selects the pinned 4.0.7 exclusive output, preserves millisecond conversion and refuses missing/ordinary/legacy result shapes. Real gated producer/runtime/DER acceptance remains required. |
| `vertex_acceptance.py` | §3 Stages 3 and 4 | Transport-free confidential packet preparation, exact private-content and signed ZDR/spend binding, live ADC/billing/API preflight, one counted non-retried generation reservation, private-frame cleanup, and redacted write-once evidence. |
| `_acceptance_common.py` | §8.1, §3 Stages 0, 3, 4 | Shared acceptance-kit helpers (canonical file hashing, OpenSSH detached signature verification, atomic write-once evidence helpers) consolidated across acceptance modules (D-408). |
| `decision_packets.py` | §§3, 4.1, 4.2, 5, 7, 8.2 | Content-bound, deterministic, write-once recommendation packets for blockers #9/#13/#14/#15/#18/#21; every human decision field stays explicitly unset. |
| `forced_alignment.py` | §4.2, §7 | Viterbi CTC forced alignment — in-house, no library. |
| `sentences.py` | §4.2, §5 | Sentence segmentation on punctuation **plus** pauses; §5 anchors. |
| `escalation.py` | §3 Stage 1 | Validator routing: log-prob quartile + model disagreement. |
| `index.py` | §2 | BM25 + character 3-grams over normalized Sorani. |
| `visual_index.py` | §3 Stage 2 | The visual half: scenes segmented to ~1 fps × 64 frames, cosine retrieval, and the top-50 → rerank → keep-5–10 contract. |
| `video_input.py` | §3 Stages 2, 3B, 5 | Putting a scene window in front of a Qwen3-VL model *at the right time*. Without `video_metadata` the processor stamps a 4.16 s window as 0.1 s long, silently. |
| `qwen_visual.py` | §3 Stage 2 | `Qwen3-VL-Embedding-2B` behind the embedding contract. Pooling read from the checkpoint, §7 role checked before the weights load, and no silent CPU fallback. |
| `boundary.py` | §3 Stage 5 | Boundary fusion. Kurdish invariant #2, at construction and at the render gate. |
| `timelens.py` | §3 Stage 5, §7 | TimeLens2's intervals as evidence, never as cuts — and only the ones that overlap the anchored sentence may move a boundary. |
| `clip.py` | §5 | The clip contract, validated. Rejection is a first-class type. |
| `captions.py` | §4.3 | RTL captions: `shaping=complex`, stack check, ASS-family-to-font coverage binding, our own line breaks, face-aware contextual Kurdish callout cards, and zero-ghosting kinetic entrance (D-379, D-380). |
| `ffmpeg_setup.py` | §4.3, §7 | Installed-wheel FFmpeg verification and Linux per-user provisioning through the authenticated pinned transaction; Windows/macOS return package-manager remediation. |
| `ingest.py` | §3 Stage 0 | 16 kHz mono audio, 1 fps proxy, shot cuts from the **source**, VAD under the ASR ceiling. |
| `ingest_cache.py` | §3 Stage 0, D-276 | Observed source/producer/tool/model and output-byte bindings for reuse; preserves invalidated evidence before regeneration. WIP: not authenticated review, an atomic loader, or protected studio-worker adoption. |
| `studio_admission.py` | Local studio, D-276, WIP | Bounded pinned DBOS schema/record inspection before deserialization: standalone read-only snapshot and caller-owned same-transaction fencing. Exact outbox identity, portable JSON, serial queue and state consistency checks; no producer, replay authority or publication. |
| `studio_runtime.py` | Local studio, D-276, WIP | Actual owned DBOS2.29.0 launch, private native lifetime lease, transactional bootstrap and same-connection raw fences; refuses foreign runtime and retains resources during bounded draining. Protected ID-only producer and HTTP adoption remain required. |
| `path_a.py` | §3 Stage 3 Path A | The Kurdish judge over the **whole** transcript as 0-based numbered sentences mapped to CTC bounds (D-344). Refuses to send a subset, and refuses to split one. |
| `topic_segmenter.py` | §3 Stage 3 C4 | Clean-room MIT TextTiling over normalized Sorani TF-IDF + character n-gram sentence embeddings (`SoraniTfIdfEmbedder`, D-345). Zero API calls, sentence-complete spans. |
| `path_b.py` | §3 Stage 3 Path B | `VideoChat3-4B` over scenes. Inputs are packed into ≤256-frame calls; every SV6D label must cite a time **inside the scene it describes**. |
| `video_reader.py` | §3 Stage 3 Path B | `MCG-NJU/VideoChat3-4B` and the SV6D prompt. The model is shown one scene starting at zero, so every time it cites is moved onto the media's clock here — the invariant alone accepts an unshifted one whenever it happens to land in range. |
| `video_grounding.py` | §3 Stage 5 | `MCG-NJU/TimeLens2-4B` grounding a query in one scene. It answers in seconds from the window's start; `VisualEvidenceInterval.from_window` moves that onto the media's clock, because an unshifted span can overlap the anchored sentence and extend the clip on footage from elsewhere. |
| `visual_pipeline.py` | §3 Stages 2–3B | Extract once → Qwen embed → top-50 retrieve → rerank every hit → bounded survivors → VideoChat3 only on those survivors, with exact ID/score provenance. |
| `keyframes.py` | §3 Stage 4 | Real source-timestamped JPEG extraction for the multimodal judge, capped at 20 images and 5 MiB per bounded read. |
| `screener.py` | §3 Stage 3/4 | Fast Two-Tier Candidate Screening Funnel (D-275): prunes candidate spans via Gemini Flash or TypeSafe Jev before Stage 4 editorial judging. |
| `reframe.py` | §3 Stage 6 | Dominant-face continuity plus strict speaker-labelled focus evidence reconciled to exclusive diarization turns; the production active-speaker associator remains external. |
| `assembly.py` | §3 Stage 6 extension | Multi-moment story assembly, opt-in cold-open hook teaser + middle-tangent story condensation (`plan_viral_story_cut`, D-378), timeline re-offsetting, and unified editorial scoring across spliced spans. |
| `cover.py` | §3 Stage 6 extension | Automatic thumbnail cover selection via face share, sharpness, and open-eyes heuristic, plus Kurdish title variants. |
| `episode.py` | §3 Stage 3/6 extension | Episode planning, multi-clip diversity selection, and consolidated episode manifest reconciliation. |
| `silence.py` | §3 Stage 6 extension | Audio-VAD sub-word CTC onset tightening (`tighten_ctc_word_onsets`, D-377), E3-safe filler excision, silence tightening, timeline shifting, and removed silence tracking in output contract. |
| `sound_design.py` | §4.2 audio finishing | Deterministic stdlib procedural cinema micro-SFX synthesis (frame-0 opening hook sub-thump and spaced jump-cut airy whooshes, D-376). |
| `brand.py` | §3 Stage 6 extension | Brand kit overlays: lower-third speaker labels from episode metadata, logo watermark, progress bar, and 2s end card (ADR D-268). |
| `condenser.py` | §3 Stage 6 extension | Multi-part narrative story arc mining, non-contiguous ramble pruning, and subtitle timeline remapping. |
| `sanity_gate.py` | §3 Stage 6 extension | Automated pre-delivery quality audit: face presence, subtitle contrast/legibility, EBU R128 audio compliance, and story integrity. |
| `checkpoint.py` | Phase 1 | Stage checkpointing and resumption engine: atomic `.done` markers with input SHA hashes. |
| `web.py` | Local studio, WIP | Explicit loopback HTTP routes for uploads, history and private previews, with compatible dashboard re-export and deferred private upload startup. Default upload root: `%LOCALAPPDATA%/HawEditStudio` on Windows, `~/.hawedit-studio` on POSIX; local `HAWEDIT_STUDIO_STORAGE_ROOT` overrides it. Existing unsafe storage is refused, not repaired or migrated. Protected durable execution, whole-studio authentication and authenticated review/export remain open. |
| `studio_youtube.py` | Local Studio intake | Imports one YouTube episode, reuses its archived source and registers its verified bytes in the private upload store. |
| `studio_ui.py` | Local studio, WIP | Sorani-first vanilla frontend: visible real-file upload, persisted response-loss recovery and exact submission intent, explicit historical job selection, measured/unknown states and guarded private preview recovery. Native responsive fixture checks are evidence, not full AA or creator-workflow acceptance. Generation, rendered revisions, authenticated approval and verified export remain unavailable. |
| `studio_uploads.py` | Local studio, WIP | Two-phase real-byte uploads in mandatory private identity-bound roots/files: opaque names, reservations, suffix-specific file-only container probing/decoding, private atomic metadata and finalization, digest checks and identity-bound failure cleanup. Actual supported media and response-loss recovery are tested; protected generation, media sandboxing, whole-studio authentication and full-gate/CI acceptance remain open. |
| `studio_generation.py` | Local studio, WIP | Strict source-ID requests and shared-parser producer preparation; measured-byte candidate views and state-preserving event projections. No invented scores or report-authorized publication. Durable execution, runtime/spending preflight, projection adoption and acceptance remain open. |
| `studio_execution.py` | Local studio, D-288, WIP | ID-only private-outbox reconstruction against finalized source bytes, current shared-builder configuration and host producer/binding selection. Refuses extra CLI capabilities and drift before creating job-scoped work. Input records contain no client token or authority; runtime/model/governance/billing/attempt/HTTP and review/export adoption remain required. |
| `studio_attempts.py` | Local studio, D-295, WIP | Distinct private SQLite initial-attempt observations bound to immutable submissions. Transactional contiguous run events/cursor, bounded strict replay and explicit private outcomes; duplicate/concurrent launches and damaged evidence refuse without repair. Retains uncertain running work after process exit, with no automatic retry, billing settlement, WSL-child quiescence or publication authority. Protected worker adoption remains required. |
| `review_candidate_cache.py` | Private recovery, D-289/D-291, WIP | Reopens required private packet members, checks typed source/clock, render request and MP4 byte binding, and independently decodes/measures retained media. Returns retained editing metadata and plan-derived output duration alongside fresh measurements. Missing/stale/malformed evidence refuses without rewriting; valid unchanged candidates still await review. Not runtime attestation, signed approval or publication authority. |
| `render_identity.py` | Private recovery, D-291, WIP | Binds structured resolved render settings, source/clip/camera/assembly inputs, current package/model metadata and actual font/tool/external asset bytes. Native stable-open checks and bounded inventories; changed or unbound retained requests refuse rather than return stale previews. Non-authorizing provenance, not human editorial review or complete runtime attestation. |
| `studio_submissions.py` | Local studio, WIP | Private immutable request/token outbox, storage fences and scoped work directories. Bounded pending/exact-ID intake refuses count/encoded-text/SQLite-VM deadline overflow without truncating work or repairing malformed records. Lost state refuses recreation. Dispatch/read confirmation is not generation/publication or recovery authority; protected supervisor, raw DBOS admission, runtime and worker adoption remain required. |
| `studio_queue.py` | Local studio, WIP | Pinned DBOS serial queue and identity-bound outbox reconciliation, including uncertain acknowledgements and completed duplicate reuse. Requires a registered protected worker; no paid-work authorization or HTTP execution is connected by this mechanism alone. |
| `studio_billing.py` | Local studio, WIP | Owner-private SQLite pre-request reservation/intent and confirmed response evidence, guarded canonical-model transport and K-preserving replay occurrences. Path/identity/permission checks fence SQLite and every upstream request/result. Trusted supervisor policy values are not authenticated authorization or an account invoice. Runtime/governance adoption and real provider cap/price validation remain required. |
| `studio_authorization.py` | Local studio, WIP | Reopens configured owner-private raw execution proof in a separate OpenSSH purpose, binding current producer, supervisor context and exact bounded policy. Wraps the actual billing journal with authority checks before replay and around every count/generate request/result. Signed references are not runtime/cloud certification; no production owner enrollment or HTTP worker is enabled. |
| `studio_host.py` | Local studio, WIP | Composes actual installed studio-profile, selected checkpoint/champion, named WSL and fresh security checks into a stable deployment description. Reopens raw owner proof, requires exact provider/project/location/confidentiality parity and binds proof separately before constructing the signed shared-pool transport. Descriptions are not capabilities; media tooling, owned worker, recovery and HTTP adoption remain required. |
| `studio_private.py` | Local studio, WIP | Shared storage error, lifetime-bound private directory/file checks, private atomic metadata and SQLite root/main/sidecar fences adopted by billing, upload and outbox stores. Creates only missing private leaves; refuses unsafe existing data without repair, deleting only known owned staging identities. Native Windows ACL/POSIX mode observations are bounded evidence, not complete race elimination, whole-studio authentication or mount certification. |
| `studio_artifacts.py` | Local studio, WIP | Manifest-scoped measured private MP4 snapshots, bounded byte ranges and digest-pinned local font, adopted by the frontend. No recursive file search or publication authorization. Protected worker, authenticated export, full browser workflow and performance acceptance remain required. |
| `studio_history.py` | Local studio, WIP | Bounded read-only historical job projections with raw-record digests, fresh disk reads and visible corruption/storage diagnostics, adopted by explicit frontend job selection. Old completion is unverified and abandoned work requires reconciliation; tokens, server paths and invented measurements are not exposed. Authoritative worker lifecycle and authenticated release remain required. |
| `candidate_review.py` | Authenticated review, WIP | D-277 owner-private immutable packets bind final QC JSON, prior plan, seven artifacts, source, configuration and producer/revision. Real detached OpenSSH verification uses host-configured authority and strict freshness/types. Receipts are descriptive; publication reopens raw proof. Job/export adoption and gate/CI acceptance remain required. |
| `candidate_publication.py` | Signed delivery, WIP | Consumes host-selected raw review proof, current producer/toolchain and private staged bytes. Fresh full decode, measurements, plan-derived sidecars and production reconciliation precede exact nine-member atomic publication. Unsigned generation stays private; labelled speaker evidence refuses when unavailable. Studio/revision/export adoption and current gate/CI remain required. |
| `log.py` | Phase 1 | Structured JSONL logging and EventSink bridge: namespaced loggers, rotating file handlers, and per-module log configuration. |
| `discovery.py` | §3 Stage 3 | The dual-path union. Nothing is dropped, per-path attribution survives, overlap does not chain. |
| `pipeline.py` | §3 | The runner. Joins every stage that can run and names every one that cannot. D-316 distinguishes recorded original ASR routing from legacy selected-output and unbound diagnostics in JSON and console; model routing is not human validation. |
| `events.py` | §3 | What a run says about itself *before* it returns: one stage-transition event per start and per end, to a sink that defaults to discarding. A skip carries the same reason the report will carry, so the timeline cannot go green over a stage that refused. Owns the JSONL ledger format both ways — `JsonlEventSink` writes it, `read_events` reads it back — so reading a run's timeline needs no durable-execution engine imported. |
| `durable.py` | — | The `hawedit-durable` CLI entry point. Parses and validates argv — including `-h`/`--help` — before importing anything that needs the `agentic` extra, so `--help` is a pure no-op regardless of whether `dbos` is installed. |
| `durable_workflow.py` | Phase 1 | The coarse DBOS workflow around `_build_and_run`: one `@DBOS.step()`. All four of Phase 1's acceptance properties verified against the installed `dbos` source rather than assumed — crash-recovered on the next `DBOS.launch()` (a real killed subprocess), deduplicated by workflow ID, cancellation observed to fail the awaiter rather than interrupt the running call, and the JSONL event ledger readable mid-run for reconnect. Also writes `report.json`, the on-disk mirror of the step's return value `agent.py` reads. |
| `agent.py` | Phase 2 | The read-only creative-director agent: `inspect_run`, `explain_run_state`, `compare_candidates`, `run_timeline`, `run_quality_checks`, one Pydantic AI tool each, reading only `report.json`/`events.jsonl`. `run_quality_checks` (D-A18) itemizes the same four gates `Clip.assert_renderable()` checks — boundary invariant reused from `boundary.py`, QC, editorial, output — rather than stopping at the first failure; a test proves `all_passed` never disagrees with `assert_renderable()` itself. Loads the generated `AppManifest` into the system prompt, with a test asserting the manifest's tool list equals the agent's real one. `work_dir` is bound at construction via `Deps`, never a model-suppliable tool argument — proven read-only by an AST scan of the module's own source, not a docstring claim. Model-agnostic: chooses no provider, no default model. |
| `proposals.py` | Phase 3 | The `hawedit-revise` CLI plus Phase 3's two mutating capabilities: propose a boundary or caption revision, validate each against the real render-gate check (`assert_boundary_invariant`/`assert_captions_within_clip` — Kurdish invariants #2/#4), commit only after an attributed, explicit "yes" and a stated `reason_code` on a real terminal, then render a real second deliverable set (MP4/ASS/SRT/EDL) from `PipelineRun.selected_sentences` — the original render and delivery untouched. `revisions/<id>.json` records carry `"kind"` so each render function refuses the other's record. Every commit outcome, including a decline or refusal, is recorded to `decisions.jsonl` via `learning.py`; `replay_decision_deltas` re-checks every approved one against today's real validator. No `pydantic_ai` import at module level, so `--help` and every function here need none of it. |
| `editor_agent.py` | Phase 3 | The agent wrapper around `proposals.py`: registers `propose_boundary_revision` and `propose_caption_revision` (caption style typed `Literal["line", "word_highlight"]`, a closed enum, never a free string). Neither `commit_boundary_revision` nor `commit_caption_revision` appears anywhere in this module's source, checked by an AST scan — the model can check whether a revision would be legal and nothing else. |
| `policy.py` | Phase 0 | The Policy Gate as a declaration: every tool any agent may register, with its approval class, plus the architecture record's never-expose list. `tests/test_policy.py` discovers every `build_*_agent` in the package and fails the build on an undeclared tool — so a capability cannot ship without someone deciding who must approve it. Blocked-capability names are refused even when declared. |
| `learning.py` | Phase 4 | The decision-delta ledger: `DecisionDelta` (`ReasonCode` + `DecisionOutcome`, validated so a human-reached decision must carry both and a refused one must carry neither), an append-only JSONL sink/reader (`events.py`'s own shape, a separate file since `RunEvent`'s schema cannot carry this). `proposals.py` is the only writer today. |
| `promotion.py` | Phase 4 | The shadow-verdict ledger (per run, `shadow_verdicts.jsonl`) and the judge promotion/rollback gate — the missing second half of `judge.py`'s already-built, never-wired `ShadowVerdict`/`decide_judge`. `promote_judge` turns a winning `JudgeDecision` into a recorded version only after a named approver and an explicit "yes"; `rollback_judge` restores the immediately preceding one. The first system-wide (cross-run) state in this branch — `.hawedit/judge_promotions.jsonl`, the same installation-level precedent `.dbos/` already set. Read-only integration: `gemini.py` does not consult `current_judge()` yet, named as a scope boundary rather than left implicit. |
| `developer_report.py` | Phase 3 | `export_developer_report`'s data model: `build_developer_report` composes and validates, never writing; `write_developer_report` is the only write and is not a tool any agent registers. Sanitized against Kurdish-script content in every free-text field (`captions.py`'s own `KURDISH_REQUIRED_GLYPHS`, reused) — a defect report is prose about the application, not a place for verbatim transcript text. |
| `diagnostics_agent.py` | Phase 3 | The agent wrapper around `developer_report.py`: registers only `export_developer_report_tool`. `write_developer_report` does not appear anywhere in this module's source, checked by an AST scan — the model can compose a report and nothing else. |
| `workflow_control.py` | Phase 3 | `start_pipeline` (D-A19), `cancel_run`/`resume_run` (D-A20/D-A21): three propose/commit pairs for a durable pipeline's whole lifecycle. `dbos_run_id_for(work_dir)` is a pure, deterministic DBOS workflow ID so `commit_start_pipeline` and `propose_cancel_run`/`propose_resume_run` always agree without a discovery file. Cancelling marks the workflow `CANCELLED` and fails its awaiter — measured not to stop a step already executing — and resuming re-enqueues a `CANCELLED`/`MAX_RECOVERY_ATTEMPTS_EXCEEDED` workflow, replaying an already-checkpointed step result instead of recomputing it. Every outcome records a `DecisionDelta` (`kind="start_pipeline"`/`"cancel_run"`/`"resume_run"`). The `hawedit-workflow {start,cancel,resume}` CLI. |
| `workflow_agent.py` | Phase 3 | The agent wrapper around `workflow_control.py`: registers `propose_start_pipeline_tool`, `propose_cancel_run_tool`, `propose_resume_run_tool` — never a `commit_*` function, checked by an AST scan. Found and fixed a real Policy Gate false positive along the way: `_FORBIDDEN_NAME_FRAGMENTS`'s bare `"pip"` matched "pipeline" — narrowed to `"pip_"` (`policy.py`) rather than renaming this tool away from the architecture record's own vocabulary. |
| `explorer_agent.py` | Phase 3 | The fourth agent (D-A22/D-A24): `inspect_artifact_tool`, `compare_versions_tool`, `list_candidates_tool`, `preview_candidate_tool`. Split from `agent.py` for a tested reason, not a stylistic one — `build_agent`'s whole toolset is pinned to *zero* parameters by `test_prompt_injection.py`, and all four of these inherently need a caller-supplied identifier or filter. Holds its own weaker, explicitly-stated guarantee instead: every parameter is an integer, a closed enum, or one of three named lookup identifiers. None of the four raises for an identifier that resolves to nothing — they report `found=False`. |
| `render_agent.py` | Phase 3 | The fifth agent (D-A25): `propose_render_tool` only. Split from `editor_agent.py` for the same kind of reason — that module's parameters are pinned to integer-or-closed-enum, and `revision_id` cannot honestly be either. `commit_render`, `render_boundary_revision` and `render_caption_revision` are all absent from this module's source, checked by an AST scan: the agent that is *about* rendering is the one whose inability to render needs a structural proof, not a promise in a prompt. |
| `smoke.py` | §3 Stages 3–4 | The one live check. Two real calls, announced and confirmed before spending. |
| `credentials.py` | — | The key store. Refuses a git-tracked target, an unverified key, and printing either. |
| `setup_panel.py` | — | One window for both credentials. Verifies with the provider before storing, masks on display, falls back to the terminal panel where there is no display. |
| `http_transport.py` | — | Shared authenticated HTTP boundary: redirects are refused before API-key or bearer headers can reach another origin. |
| `gemini.py` | §3 Stage 4 | `gemini-2.5-pro` behind the judge interface: schema-enforced output, real token counts, and fail-closed confidential routing. |
| `judge.py` | §3 Stage 4 | The judge contract: shadow never routed, 200K tier ceiling, promotion only on evidence. |
| `delivery.py` | §2 | The SRT sidecar (clip timeline) shares §4.3.5's word-aligned RTL breaks with ASS; the CMX 3600 EDL (source timeline) writes SMPTE drop-frame for NTSC 30000/1001 and refuses other unsupported fractional rates. |
| `artifact_bundle.py` | §2 | Private staging and atomic, write-once publication of the exact ASS/MP4/SRT/EDL/JSON delivery directory. |
| `atomic_fs.py` | §2, §7 | Native cross-platform no-replace directory publication shared by delivery bundles and checkpoint provisioning; unsupported POSIX platforms fail closed. |
| `render.py` | §3 Stage 6 | Cut, 9:16 crop, `shaping=complex` burn-in, encode. Refuses an unusable encoder rather than substituting. |
| `environment.py` | — | Binds the canonical `.venv`, editable distribution root, supported Python/project versions and active exact requirements to this checkout before the gate runs. |
| `host_lock_hashes.py` | — | Generated source-bound SHA-256 identities for every supported host dependency lock. |
| `gpu_runtime.py` | §6 | Exact dual-3090-Ti CUDA/Torch identity plus real bfloat16 compute on both cards; refuses version, visibility, topology, capability or memory drift. |
| `gate.py` | — | Positive evidence that the test step ran: the gate reads the report, not the exit code. |
| `release.py` | — | Exact-SHA official main-gate proof, clean-HEAD double-build wheel reproducibility, runtime-data validation and atomic checksummed provenance. |
| `release_approval.py` | — | Independent four-payload, hosted-run and attestation verification; deterministic unset owner packet; detached OpenSSH decision verification; never tags, pushes or publishes. |
| `cli.py` | — | Shared entry-point rules: `use_utf8_streams` pins stdout/stderr to UTF-8; `machine_readable_stdout` reserves stdout for one parseable document; `program_name` makes help name the installed launcher or pasteable `python -m` command. |
| `collisions.py` | §4.1 | The collision table itself, and the incidence measurement over a real lexicon. |
| `corpus_import.py` | §8.1 | Public-corpus import that refuses to invent dialect, condition or duration. |
| `models.py` | §7 | Which §7 components this machine actually has, plus trusted source/revision/byte identities and reader/writer checkpoint binding. |
| `model_fetch.py` | §7 | Installed-wheel checkpoint planning, private resume validation, exact byte verification and atomic no-replace publication. |
| `windows_security.py` | §7 | Native protected-DACL creation and inspection for Windows checkpoint staging. |
| `native_process.py` | Local studio, D-308, WIP | Held Windows creation/job/image handles, suspended assignment, explicit STD inheritance and root/observed-member shutdown. Not complete producer-resource, bounded IO, Linux, billing or publication authority; protected producer adoption remains required. |
| `native_io.py` | Local studio, D-309/318, WIP | Fair overlapped input/output with independently inspected private pipe ACLs, combined or explicitly independent output bounds, finite deadlines and retained uncertain IO. Native bytes/exit codes do not grant producer, Linux, billing, review or publication authority. |
| `bounded_audit_io.py` | Local studio, D-318, WIP | Deadline covers original-root completion and output EOF, with independent scanner stream caps, original Windows native IO or nonblocking POSIX descriptors. Refuses uncertain reuse and linked launcher substitution; not protected Linux/effects or accepted security authority. |
| `linux_control.py` | Local studio, D-313, WIP | Bounded Linux owner request/challenge framing over original anonymous pipes, kernel file-description identity, creator-thread ownership and sticky refusal. No registered producer, GPU/provider reconciliation, attempt release or HTTP generation authority. |
| `linux_scope.py` | Local studio, D-319, WIP | Kernel-credentialed, EOF-sealed original namespace/init/member handoff, pidfd namespace queries and retained description anchors, bounded original stop and uncertainty refusal. No owner-death bootstrap, model byte admission, GPU/billing settlement, protected producer or HTTP generation authority. |
| `linux_bootstrap.py` | Local studio, D-320, WIP | Sealed selected utility ELF and original self-owner pidfd anchors; direct fork-child-only parent-death admission and FD exec, isolated child control descriptors. Not admission of interpreter/libraries/source/models/input, GPU/provider/billing drain, protected producer, HTTP generation or publication. |
| `linux_snapshot.py` | Local studio, D-323, WIP | Independently owned exact hash/size regular-file copies, private readonly tmpfs, capability drop and namespace-reentry fence; live original owner/namespace/root-description anchored paths and foreign-description refusal. Conservative data-tree capacity, not complete interpreter/runtime/model/input closure, general sandbox, GPU/effect reconciliation, producer/HTTP or publication authority. |
| `linux_rooted_worker.py` | Local studio, D-329, WIP | Typed immutable image/argv/environment declaration and non-returning original PID2 entry. Authenticated prepared namespace/root binding, copied-byte verification, outside-FD closure, mandatory shared Landlock/notification fence and original registry before actual exec. Component/native diagnostics only; no complete SDK/model/controller/resource/producer or release authority. |
| `linux_worker_resources.py` | Local studio, D-329, WIP | Optional immutable finite diagnostic AS/CPU/NOFILE/CORE declarations, original zero-capability PID2 enforcement and exact kernel readback before copied exec. No controller/shared limits, production RSS/VRAM/effect or model-release authority. |
| `linux_rooted_launch.py` | Local studio, D-329, WIP | Default-off typed Snapshot controller: owns original stopped PID2 and original channels before copy, binds immutable command/image, exchanges prepared/joined owner observations, services bounded registry/broker/output, drains and restores final controller policy before result release. Diagnostic ceiling only; GPU, complete SDK/model/resource/producer and publication admission remain refused or unimplemented. |
| `linux_thread_registry.py` | Local studio, D-328, WIP | Opt-in private PID1 kernel-birth/exec registration before resumption, original task-description custody, bounded ptrace/thread-creation authority and complete original-member drain. Not typed Snapshot command/broker, fresh copied SDK/model/resource admission, protected producer, verified ZAR generation or security/CI acceptance. |
| `linux_thread_name.py` | Local studio, D-328, WIP | Original-listener ABI/description custody, bounded copied open/openat requests and genuine atomic comm FD injection for registered original threads only. Independent absolute controller deadline preserves existing one-shot alarms and refuses custom/periodic watchdog replacement. Not a general file service, typed Snapshot command, model/resource/owner/producer or publication admission. |
| `vex.py` | §6/§7 | Identity-bound WSL-ASR vulnerability disposition gate over pip-audit output and runtime receipts. |
| `repurposing.py` | §8.2 | Per-path Recall@K, temporal IoU, misleading-edit rate, cost per source hour. |
| `measure.py` | Phase 1; D-290 WIP | Independent MP4/ASS measurement: container, loudness, pauses, scene cuts, face presence and caption ink/contrast, with zero imports of render or pipeline. Explicit-reference optional VMAF checks compatible complete decoded clocks and bounded native observations; missing/invalid evidence remains unknown, never static95. Undefined global PSNR, speaker identity and editorial fidelity are not inferred. |
| `timeline.py` | Editorial | Schema-compliant OpenTimelineIO (`.otio`) timeline and marker generator for DaVinci Resolve Studio handoff with colored editorial markers for Hook, Payoff, Punch-Ins, and Speaker turns. |
| `resolve.py` | Editorial | DaVinci Resolve Studio live editorial integration bridge conforming 9:16 vertical timelines, EDL cuts, and editorial markers. |
| `content_type.py` | Editorial | Content-type profiles (podcast, interview, news, social) driving editorial durations, caption styling, and camera pacing (Task T4.5, ADR D-265). |
| `comparison_kit.py` | Phase 5 | Versioned A/B and legacy descriptive ratings, strict duplicate/schema/map validation, Sorani forms and confidence-specific independent Wilson references. Unknown paired evidence stays unknown; no preference-derived QC or superiority approval. `tests/test_comparison_contract.py` covers PC1-PC7. Staging is currently deterministic/unsealed; verified clustered studies and signed fidelity review remain required (Task T5.1, H7). |
| `edit_plan.py` | Visual Editor | Unified visual edit contract, editorial brief, effective configuration, and source-to-output time mapping with deterministic multi-cut conforming across EDL, SRT, and OpenTimelineIO artifacts. |
| `observation.py` | Visual Editor | Visual observation inventory partitioning source media into unknown, scanned, sampled, and model-inspected evidence while protecting static verbal speech from novelty-biased suppression. |
| `story.py` | Visual Editor | Grounded narrative story relations connecting canonical sentences to visual evidence IDs with required context preservation. |
| `shot_plan.py` | Visual Editor | Shot-by-shot visual plan requiring editorial purpose, source evidence grounding, layout strategies, and protected content regions before rendering. |
| `shot_composition.py` | Visual Editor | Whole-shot visual composition and camera path stabilization preserving required content without crop jitter and selecting source-preserving alternatives. |
| `timing_continuity.py` | Visual Editor | Timing tightening, meaningful protected pause preservation, reaction cutaway contemporaneity validation, and word boundary protection. |
| `caption_layout.py` | Visual Editor | Content-aware caption layout avoiding essential visual regions without text drift, silent shrinking, or unresolvable occlusions. |
| `visual_saliency.py` | Visual Editor, V8 (D-410, D-411, D-412) | Zero-VRAM CPU-ONNX/landmark visual saliency, temporal graphics/overlay detection, yaw-invariant facial kinematics, PTS-driven ULP/VFR frame sampling, and unified 2D caption/card placement solver. |
| `render_critic.py` | Visual Editor | Post-render sequence critique inspecting temporal output and source context, reporting grounded defects, and refusing unsupported all-clear claims. |
| `visual_repair.py` | Visual Editor | Bounded iterative defect repair enforcing stop rules (non-improvement, oscillation, budgets) without changing speech text or self-approving. |
| `workflow_recovery.py` | Visual Editor / recovery WIP | Recovery/checkpoint, billing reconciliation and legacy package helpers. D-292 resource preflight validates capacity, uses an exclusively owned synchronized temporary probe, and preserves pre-existing evidence. Generic cleanup/publication helpers are not protected-worker authority; complete adoption and acceptance remain separate. |
| `visual_scorecard.py` | Visual Editor | Descriptive proposal/refusal accounting and contamination checks; current bounds are diagnostic, not preregistered episode/reviewer inference. Supplied metrics or sign-off names cannot authorize release, superiority or 10/10. `tests/test_acceptance_authority.py` covers the authority boundary. |
| `usable_rate.py` | Phase A7 / F3, D-352 WIP | Stdlib-only human reel verdict ledger (`evidence/usable-rate.csv`) and summary CLI (`python -m hawedit.usable_rate add\|summary`) tracking `publishable`/`needs_fix`/`unusable` counts with SHA-256 + commit provenance and Wilson 95% confidence bounds against the `0.62` OpusClip baseline and `0.80` target. |
| `contact_sheet.py` | Phase E1, D-353 WIP | CPU-only per-reel 4-column visual contact sheet generator (`python -m hawedit.contact_sheet` and post-publish hook) extracting `FIRST` (`0 ms`), pre/post cut frame pairs via `VisualEditPlan` or `probe_scene_cuts`, explicit non-black `FILLER` cells, and a full-width enlarged caption crop saved beside each reel as `<clip_id>.contact-sheet.jpg`. |
| `audio_signals.py` | Stage 3 Multimodal, D-356 WIP | Deterministic CPU per-sentence acoustic energy, 100 ms burst, speech-rate, pause, and excitement profiler (`analyze_sentence_audio`) plus gold teaser-overlap precision/recall/F1 evaluator (`evaluate_teaser_overlap`). |
| `caption_polish.py` | Stage 6 Captions, D-358 WIP | Clip-only Sorani display-caption polisher (`deduplicate_micro_stutters`, `polish_clip_sentences`) enforcing strict CTC timestamp preservation, `<=25%` edit-distance guardrails, and zero mutation of `raw.json` / `clip.transcript`. |
| `v8/__init__.py` | V8/V9 Production Suite, D-382..D-392 | Public exports for the HawEdit V8/V9 Lean Multimodal Director & Client-Ready Production Suite (`python -m hawedit.v8`). |
| `v8/__main__.py` | V8/V9 Production Suite, D-382, D-388..D-391, D-412 | Standalone V8/V9 CLI supporting single-clip compile (`--style-preset`, `--client-pack`, `--keep-overlay`, `--cut-picker-mode`, `--camera-planner`, `--export-otio`, `--platform-profile`), `episode` multi-reel batch, `otio-export`, `remux-subs`, `calibrate`, and `doctor` preflight subcommands. |
| `v8/schema.py` | V8 Lean Director, D-382 | Frozen `DirectorScript` dataclasses, JSON round-trip, `validate_director_script()` (Hard Camera Restraint Law `<= 25%` moving / `>= 75%` locked `1.00x`, zero sway), and `compile_restrained_camera_filter()`. |
| `v8/director.py` | V8/V9 Director, D-384, D-386, D-391 | Unified `DirectorBrain` protocol with explicit `GeminiVideoDirector`, hardened `LocalOmniDirector` (`omni`/`vision`/`text` modality, `<think>` stripping), and `OfflineRestrainedDirector`, plus 480p@2fps Watch-Before-Ship critic. |
| `v8/tiktok_subs.py` | V8/V9 Captions, D-383, D-388 | Viral TikTok Sorani RTL subtitle chunker (`1–2` words, max `3` only if `<= 14` chars, never `4+`), Skia+HarfBuzz RGBA spring-bounce pill overlay renderer with 5 presets, speaker bio lower-third, outro end card, and pure `libass` fallback. |
| `v8/styles.py` | V9 Brand Kits, D-388 | 5 curated WCAG >= 7:1 agency subtitle/brand presets (`viral_gold`, `crimson_punch`, `executive_cyan`, `luxury_minimal`, `broadcast_news`) with strict `#RRGGBB` accent overrides and camera-restraint caps. |
| `v8/asd.py` | V8 Lean Director, D-385 | Dual-backend audio-visual active speaker detection (`light_asd_onnx` + default `mouth_av_corr`) and rock-steady median `compute_locked_shot_crops()` planner with anti-ping-pong hysteresis. |
| `v8/compiler.py` | V8/V9 Compiler, D-382..D-388 | End-to-end V8/V9 clip orchestrator (`compile_v8_clip`) wiring Perceive -> Direct -> Validate -> Preset Camera Restraint -> Compile -> Forensic Grill (`D-387`) -> Watch-Before-Ship Critique -> `.v8.overlay.mov` cleanup. |
| `v8/delivery_pack.py` | V9 Delivery Pack, D-390 | Complete client handoff bundle (`ClientDeliveryPack`: `.v8.srt`, `.v8.edl`, `.v8.otio`, `.v8.cover.png`, `.director.json`, `.grill.json`), verified `.v8.overlay.mov` cleanup, and zero-CDN RTL Kurdish `client-review.html` gallery. |
| `v8/episode.py` | V9 Episode Batch, D-389 | One-command full-episode multi-reel batch compiler (`compile_v8_episode`) and deterministic offline acoustic+Kurdish arc discovery (`discover_viral_arcs_offline`) with Stage 0/1 OmniASR or `--transcript` input. |
| `v8/doctor.py` | V9 Preflight Doctor, D-391, D-417 | Fast 7-check read-only team preflight diagnostic (`run_v8_doctor`, `format_doctor_report`, `--live-check`) probing GPU/NVENC, FFmpeg RTL, Skia+HarfBuzz, WSL ASR, Gemini credentials, Local LLM models, and disk space. |
| `v8/nle_export.py` | Beta 1.0 NLE Exporters, D-417 | Pure-stdlib native project exporters for CapCut/Jianying Desktop (`.capcut.zip` + optional path-guarded local draft install with RTL `Vazirmatn` text track), Premiere Pro / DaVinci Resolve FCP7 XML (XMEML v5), and Final Cut Pro FCPXML 1.10. |
| `v8/style_cloner.py` | Beta 1.0 Style Cloner, D-417 | Reference-video HSV lower-third/upper-band palette extraction, WCAG `>= 4.5:1` contrast clamp, motion-restraint calibration, swatch preview PNG, and portable `.stylepack.zip` creation/loading with zip-slip guard. |
| `v8/collections.py` | Beta 1.0 Thematic Collections, D-417 | Cross-episode Sorani stem clustering into numbered multi-part series (`بەشی ١/٢`, `بەشی ٢/٢`, …), `collections.json` manifest writer, and optional 1080×1920 FFmpeg compilation stitcher. |
| `mcp_server.py` | Beta 1.0 MCP Server, D-417 | Pure-stdlib newline-delimited JSON-RPC 2.0 MCP server (`2024-11-05`) over stdio (`python -m hawedit.mcp_server` / `python -m hawedit.v8 mcp`) exposing 7 fail-stop tools (`hawedit_doctor`, `hawedit_inspect_clip`, `hawedit_remux_subs`, `hawedit_export_nle`, `hawedit_clone_style`, `hawedit_build_collections`, `hawedit_compile_episode`). |
| `editorial/__init__.py` | HawEdit vNext Core IR, D-412 | Public exports for the immutable rational-time `EditorialPlan` IR, verifier, compiler, and OpenTimelineIO 0.18.1 round-trip adapter (`src/hawedit/editorial/`: `time.py`, `source.py`, `plan.py`, `verify.py`, `otio_adapter.py`, `compile.py`). |
| `editorial/time.py` | HawEdit vNext Core IR, D-412 | Exact rational media time (`RationalSeconds`, `RationalInterval`, `StreamTimebase`) and drift-free discrete frame/sample boundary mapping. |
| `editorial/source.py` | HawEdit vNext Core IR, D-412 | Immutable `Source` provenance, canonical `Token` / `TokenRevision`, display normalization views, and `Observation` coordinate-space records. |
| `editorial/plan.py` | HawEdit vNext Core IR, D-412 | Immutable `EditorialPlan` IR, per-occurrence `SpanUse` mapping (`SourceOccurrenceMapping`), `Beat`/`Decision` records, and style-isolated content-addressed cache keys. |
| `editorial/verify.py` | HawEdit vNext Core IR, D-412 | Strict fail-stop `verify_editorial_plan()` enforcing token immutability, repeat provenance, context closure, contemporaneous L/J-cut anchors, and Sutherland-Hodgman placement checks. |
| `editorial/otio_adapter.py` | HawEdit vNext Core IR, D-412 | Pure-Python OpenTimelineIO 0.18.1 JSON exporter, importer, explicit loss declaration tracker, and sub-frame/zero-sample `verify_otio_roundtrip()` verifier. |
| `editorial/compile.py` | HawEdit vNext Core IR, D-412 | Deterministic `compile_editorial_plan()` (overlay schedules, DSP splice/gain breakpoints, QC expectations) plus read-only Core (`plan_from_span_records`) and V8 (`plan_from_v8_artifacts`) adapters. |
| `audio_craft.py` | HawEdit vNext §3E, D-412 | Ballium guarded RMS-valley cut picker (`snap_cut_to_rms_valley`), splice solver/blender (`solve_audio_splice`, `blend_audio_splice`), room-tone synthesis, speech-intelligibility-capped stem beat ducking, and NumPy WPE dereverberation. |
| `story_context_graph.py` | HawEdit vNext §3A, D-412 | Source-grounded Sorani/Persian discourse cue analysis, context-dependency graph closure checking, and bounded beam story assembler (`assemble_story_beam`). |
| `editorial_camera.py` | HawEdit vNext §3B, D-412 | Semi-Markov DP virtual camera and L/J-cut planner (`plan_editorial_camera`) with eyeline/scale grammar, contemporaneous reaction validation, and decision-log telemetry. |
| `placement_optimizer.py` | HawEdit vNext §3C, D-412 | Uncertainty-dilated spatial-temporal placement and framing optimizer (`optimize_placements`) with exact scanline trapezoid obstacle avoidance and short-form platform UI exclusion zones (`reels`, `tiktok`, `shorts`, `generic`). |
| `grounded_graphics.py` | HawEdit vNext §3D, D-412 | Typed source-grounded motion-graphic grammar (lower-third, numeral callout, comparison, timeline), WCAG contrast enforcement, and paired placebo arm compiler. |
| `causal_taste.py` | HawEdit vNext §3F, D-412 | Doubly-robust off-policy causal taste evaluator (`evaluate_policy_doubly_robust`), order-invariant `policy_digest`, and disjoint show-split pairwise preference learner (`fit_pairwise_preference_model`). |
| `gpu_scheduler.py` | HawEdit vNext §4, D-412 | Dual-GPU scheduler with mandatory 3 GiB VRAM safety reserve and release licence/asset BOM validator hard-rejecting NonCommercial and copyleft violations. |
| `blind_eval_protocol.py` | HawEdit vNext §7, D-412 | Executable falsifiable blind-evaluation protocol with cluster bootstrap, Holm-Bonferroni correction, kill criteria, and Phase 1 paired profiler harness. |



## Two conventions worth knowing before reading the code

**Unmeasured is `None`, never `0.0`.** An item with no annotated entities has no
named-entity error; a corpus of 30-second clips has no long-audio failure rate. Returning
zero would render in a report as a perfect score. §1: "Fail visible, not silent."

**A number carries its provenance or it is not a number.** Throughput records the machine it
was measured on and refuses cross-hardware comparison (§3 Stage 1). Accuracy records the
adapter class that produced it, so a run driven by a test double cannot be read as a run on
real weights. Reports carry the corpus coverage they ran on, so a headline CER from an
incomplete set never looks unqualified.

## Attribution (licence obligations, §7 and D-002)

- `pyannote/speaker-diarization-community-1` — CC-BY-4.0, attribution required.
- KLPT — Sina Ahmadi, CC-BY-SA-4.0, attribution required; share-alike attaches if the rule
  tables are ever adapted.
- ASS + libass/HarfBuzz/FriBidi — LGPL/GPL, attribution required.
- Noto Naskh Arabic (The Noto Project Authors) — OFL-1.1. The licence must accompany the
  font: `assets/fonts/OFL.txt` ships beside it.
- Vazirmatn (The Vazirmatn Project Authors) — OFL-1.1. The offline studio ships the existing
  font bytes with provenance, `assets/fonts/Vazirmatn-COPYRIGHT.txt` and the full OFL text.
  Both bundled fonts have distinct release SBOM entries.

These must appear in shipped product documentation. `registry.attribution_notices()` generates
the list, and `tests/test_claims.py` asserts this section matches it **in both directions** —
this list had already drifted from its generator in both, which is what §10 calls a known risk
with a stated mitigation. Until D-168 the comparison was on the *subjects* only, so a bullet
could state a licence its subject does not have; the licence each notice carries, and its
share-alike claim, are now checked against the whole bullet, and each registry licence against
BLUEPRINT §7's own Licence column. Models come from §7's registry; the font comes from
`registry.SHIPPED_ASSETS`, because a font is not a model and §7's table is not ours to widen.
