"""Putting a scene window in front a Qwen3-VL-family model, in the right place in time.

Three §7 models take video this way — `Qwen3-VL-Embedding-2B` (§3 Stage 2),
`MCG-NJU/VideoChat3-4B` (§3 Stage 3 Path B) and `MCG-NJU/TimeLens2-4B` (§3 Stage 5) — so this
is one module rather than a thing each adapter re-derives. It exists because of a measurement.

**The defect this module is about.** Hand a Qwen3-VL processor a list of pre-extracted frames
and it emits timestamp tokens into the prompt — `<0.0 seconds>`, `<2.5 seconds>` — which is how
the model is told *when* each frame group happened. With no metadata it falls back to assuming
24 fps, and §3 Stage 2's frames are **one second apart**. Measured on the real fixture: a
**4.162-second** window sampled at 1 fps reached the model stamped `0.0` and `0.1` seconds. Forty
times compressed, and nothing anywhere reports it.

Neither obvious repair works. An `fps` key inside the video content dict is accepted and
ignored: `input_ids` come out byte-identical for `fps=1`, `fps=24`, `fps=2` and no fps at all.
A `video_metadata` key inside the content dict is equally inert. What works is `video_metadata`
as a **top-level argument** to `apply_chat_template`, which is why `window_video_metadata`
exists and why it is not a detail a caller should be trusted to remember.

Why it matters differently for each model:

* Stage 2's embedding is *silently* wrong — a vector for footage the model placed in the wrong
  100 ms. `visual_index.SceneWindow` already refuses a window that quietly lowers its own frame
  rate, on the grounds that "the resulting embedding is indistinguishable from an honest one".
  This is that same failure one layer down, past that guard.
* Stage 5's TimeLens2 **returns intervals**, and M6.1 built a relevance gate that compares them
  against the anchored sentence. Intervals from a model told the window is 0.1 s long are not
  wrong by a little.

**Timestamps are window-relative, and that is deliberate.** The model is shown one window and
told how long it is, so what comes back is measured from the window's start. Absolute media time
is `window.in_ms + t`, and adding it is the caller's job — `SceneWindow` already carries the
offset. `boundary.py` takes media-absolute milliseconds, so an interval handed straight from a
model into fusion is off by the window's start. See D-049.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from hawedit.captions import find_ffmpeg
from hawedit.visual_index import TEMPORAL_PATCH_FRAMES, SceneWindow

__all__ = [
    "TEMPORAL_PATCH_FRAMES",
    "TIMESTAMP_TOKEN",
    "FrameCountMismatch",
    "TimestampsOutsideWindow",
    "VideoInputError",
    "WindowFrames",
    "align_to_patch_grid",
    "assert_frames_reached_model",
    "assert_timestamps_span_window",
    "extract_window_frames",
    "frames_seen_by_model",
    "load_window_images",
    "prompt_timestamps",
    "video_content",
    "window_batch",
    "window_video_metadata",
]

# What the Qwen3-VL chat template writes into the prompt to place each temporal group in time.
TIMESTAMP_TOKEN: Final = re.compile(r"<([0-9]+(?:\.[0-9]+)?) seconds>")

# Both templates write the stamp with `f"<{t:.1f} seconds>"`, so a value read back out of the
# prompt can sit up to half of the last printed digit below the number the processor computed.
PRINTED_PRECISION_S: Final = 0.05

# The rate a Qwen3-VL processor falls back to when it is told nothing — the defect D-049 is
# about. Kept as a constant so the guard's message can name the counterfactual it is refusing.
_ASSUMED_FPS: Final = 24.0
_REPARSE_FLAG: Final = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_DirectoryIdentity = tuple[int, int]


def _last_stamp_floor(frames: WindowFrames) -> float:
    """The earliest a correct prompt can place this window's final temporal group.

    Derived rather than tuned. Both templates stamp a group with the mean of its frames' times,
    and a frame's time is its index divided by the sampling rate — so the largest stamp a
    correct processor can write is `(count - 1) / fps`, and the *smallest* is that halved: one
    group spanning every frame, stamped at its midpoint. Any finer grouping puts the last stamp
    higher, so this is a floor for every grouping at once.

    The previous bar was "half the window", which silently assumed Qwen3-VL's pairing. Measured,
    `MCG-NJU/VideoChat3-4B` merges **four** frames per group and resamples first, so six frames
    of a 1400 ms window become one group stamped 0.6 s — 42.9% of the window, and the old bar
    rejected all three of the fixture's windows. It rejected them for being correct: 0.625 s is
    exactly `(6 - 1) / (2 x 4)`, the midpoint of frames at 0.00 … 1.25 s.

    The bar still separates the failure it was written for by a wide margin, because that
    failure scales every stamp by `fps / 24`:

        window   frames  fps   floor    real stamp   at 24 fps
        s0:w0    6       4.0   0.5750   0.600        0.1000
        s1:w0    6       4.0   0.5750   0.600        0.1000
        s2:w0    5       4.0   0.4500   0.500        0.0833

    D-057.
    """
    return (frames.count - 1) / (2 * frames.window.fps) - PRINTED_PRECISION_S


class VideoInputError(RuntimeError):
    """A scene window could not be presented to a model honestly."""


class FrameCountMismatch(VideoInputError):
    """ffmpeg returned materially fewer frames than the window plans for."""


class TimestampsOutsideWindow(VideoInputError):
    """The prompt places the window's frames somewhere the window is not."""


def _owned_directory_identity(path: Path) -> _DirectoryIdentity:
    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise VideoInputError(f"could not inspect private frame directory {path}: {exc}") from exc
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or bool(getattr(metadata, "st_file_attributes", 0) & _REPARSE_FLAG)
    ):
        raise VideoInputError(f"private frame directory is a link or reparse point: {path}")
    return metadata.st_dev, metadata.st_ino


def _remove_private_frames(path: Path, identity: _DirectoryIdentity) -> bool:
    """Remove only one extraction directory still owned by this call."""
    active_error = sys.exception()
    try:
        if _owned_directory_identity(path) != identity:
            raise VideoInputError(f"private frame directory identity changed: {path}")
        children = tuple(path.iterdir())
        for child in children:
            metadata = os.lstat(child)
            if stat.S_ISDIR(metadata.st_mode) or bool(
                getattr(metadata, "st_file_attributes", 0) & _REPARSE_FLAG
            ):
                raise VideoInputError(
                    f"refusing to recursively remove unexpected frame content: {child}"
                )
        for child in children:
            child.unlink()
        path.rmdir()
        return True
    except (OSError, VideoInputError) as cleanup_error:
        message = f"private visual frame cleanup failed for {path}: {cleanup_error}"
        if active_error is not None:
            active_error.add_note(message)
            return False
        raise VideoInputError(message) from cleanup_error


@dataclass(frozen=True, slots=True)
class WindowFrames:
    """The frames actually extracted for one window, and how many there really are.

    `SceneWindow.frame_count` is a *plan* — `ceil(duration × fps)`. ffmpeg's `fps` filter is
    the fact, and the two differ systematically, because that filter samples at interval
    *centres*: over 4.162 s at 1 fps it emits frames at 0.5, 1.5, 2.5, 3.5 — **four**, where
    `ceil` predicts five. Measured across three window lengths on the fixture:

        4162 ms, 1 fps   plan 5   actual 4   (centres 0.5 1.5 2.5 3.5)
        1400 ms, 1 fps   plan 2   actual 1   (centre 0.5; 1.5 is past the end)
        1362 ms, 1 fps   plan 2   actual 1

    So the plan runs one high whenever the duration is not a whole number of frames. Carrying
    the measured count is the rule M3.4 established for render, where
    `RenderResult.duration_ms` was the request echoed back and the file was never opened.
    """

    window: SceneWindow
    paths: tuple[Path, ...]
    _owner_dir: Path | None = None
    _owner_identity: _DirectoryIdentity | None = None
    _cleaned: bool = field(default=False, init=False, repr=False, compare=False, hash=False)

    def __post_init__(self) -> None:
        if not self.paths:
            raise FrameCountMismatch(
                f"no frames were extracted for {self.window.window_id}. An empty window "
                f"embeds to nothing, and 'nothing' is not a description of that footage."
            )
        if (self._owner_dir is None) != (self._owner_identity is None):
            raise ValueError("owned WindowFrames need both a directory and its identity")

    @property
    def count(self) -> int:
        """Frames that exist on disk — not `window.frame_count`, which is the plan."""
        return len(self.paths)

    def cleanup(self) -> None:
        """Delete extracted source pixels when this value owns them; injected frames are inert."""
        if self._cleaned:
            return
        if (
            self._owner_dir is not None
            and self._owner_identity is not None
            and _remove_private_frames(self._owner_dir, self._owner_identity)
        ):
            object.__setattr__(self, "_cleaned", True)


def extract_window_frames(
    video: Path,
    window: SceneWindow,
    dest_dir: Path,
    ffmpeg: Path | None = None,
) -> WindowFrames:
    """Sample `window`'s frames at the window's own rate, into `dest_dir`.

    The rate comes from `window.fps` rather than a constant: `SceneWindow` carries it precisely
    because 64 frames is only §3 Stage 2's published setting when they are 64 frames of one
    second each, and it refuses a window that lowered the rate to fit.

    Raises:
        VideoInputError: no ffmpeg, or ffmpeg failed.
        FrameCountMismatch: more frames than the window plans for, or more than one short. One
            frame of slack is the tail-rounding the `fps` filter really produces (measured: 5
            planned, 4 emitted, on a window whose duration is not a whole number of frames).
            Two or more short means the window runs past the end of the media, and an embedding
            of the frames that happened to exist would describe less footage than it claims.
    """
    binary = ffmpeg or find_ffmpeg()
    if binary is None:
        raise VideoInputError("no ffmpeg available — run hawedit-ffmpeg-setup")

    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        extraction_dir = Path(tempfile.mkdtemp(prefix=f".{window.window_index:03d}-", dir=dest_dir))
        extraction_identity = _owned_directory_identity(extraction_dir)
    except (OSError, VideoInputError) as exc:
        raise VideoInputError(
            f"could not create a private frame directory under {dest_dir}: {exc}"
        ) from exc
    succeeded = False
    try:
        pattern = extraction_dir / f"{window.window_index:03d}_%04d.jpg"
        try:
            result = subprocess.run(
                [
                    str(binary),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-ss",
                    f"{window.in_ms / 1000:.3f}",
                    "-t",
                    f"{window.duration_ms / 1000:.3f}",
                    "-i",
                    str(video),
                    "-vf",
                    f"fps={window.fps}",
                    "-frames:v",
                    str(window.frame_count),
                    "-y",
                    str(pattern),
                ],
                capture_output=True,
                check=False,
                timeout=max(60.0, 10.0 + 4.0 * (window.duration_ms / 1000)),
            )
        except subprocess.TimeoutExpired as exc:
            raise VideoInputError(f"ffmpeg timed out extracting {window.window_id}: {exc}") from exc
        except OSError as exc:
            raise VideoInputError(f"cannot launch ffmpeg for {window.window_id}: {exc}") from exc
        if result.returncode != 0:
            raise VideoInputError(
                f"ffmpeg failed extracting {window.window_id} "
                f"({result.returncode}): {result.stderr.decode('utf-8', 'replace')[-400:]}"
            )

        # Judge what this invocation's ffmpeg actually delivered before HawEdit drops a parity
        # frame. The old order graded the trimmed tuple and refused the valid 36-planned /
        # 35-delivered / 34-kept case measured on the 38-minute file. D-136.
        extracted = tuple(sorted(extraction_dir.glob(f"{window.window_index:03d}_*.jpg")))
        if len(extracted) > window.frame_count:
            raise FrameCountMismatch(
                f"{window.window_id} planned {window.frame_count} frames and ffmpeg produced "
                f"{len(extracted)}. More frames than the plan means the ceiling §3 Stage 2 sets "
                f"is not the ceiling being enforced."
            )
        if len(extracted) < window.frame_count - 1:
            raise FrameCountMismatch(
                f"{window.window_id} planned {window.frame_count} frames over "
                f"{window.duration_ms} ms and ffmpeg produced {len(extracted)}. One frame of tail "
                f"rounding is normal; this is {window.frame_count - len(extracted)}. The window "
                f"likely runs past the end of the media, and an embedding of whatever frames "
                f"existed would describe less footage than the window claims."
            )

        # An odd count is padded by the processor **repeating the last frame** (D-060), so the
        # model would see a frame that was never filmed at the moment the window ends. Dropping
        # the last real frame instead costs at most one sampling interval and preserves reality.
        paths = extracted
        if len(paths) % TEMPORAL_PATCH_FRAMES and len(paths) > TEMPORAL_PATCH_FRAMES:
            paths = paths[: len(paths) - len(paths) % TEMPORAL_PATCH_FRAMES]
        frames = WindowFrames(
            window=window,
            paths=paths,
            _owner_dir=extraction_dir,
            _owner_identity=extraction_identity,
        )
        # A window the plan says is temporal, arriving as a single still, is the exact failure
        # §7 excludes CLIP for — "frame-averaging loses temporal structure" — reached from the
        # other direction: there is no structure left to lose. It is also invisible downstream,
        # because `video_content` will wrap one frame in a video block and the embedding looks
        # like any other. Measured: the fixture's 1400 ms scenes plan 2 frames at 1 fps and
        # yields 1.
        if window.frame_count >= 2 and frames.count < 2:
            raise FrameCountMismatch(
                f"{window.window_id} is {window.duration_ms} ms and planned "
                f"{window.frame_count} frames at {window.fps} fps, but only {frames.count} frame "
                f"exists. A one-frame video has no temporal structure at all, and its embedding "
                f"is indistinguishable from an honest window's. Raise the window's fps — "
                f"`SceneWindow` permits any rate at or above §3 Stage 2's reference "
                f"{window.fps} and enforces the 64-frame ceiling against it — or treat this "
                f"scene as a still deliberately."
            )
        succeeded = True
        return frames
    finally:
        if not succeeded:
            # The unique directory is this call's ownership boundary. Cleanup cannot consume a
            # prior call's valid frames or caller-owned files with a matching name.
            _remove_private_frames(extraction_dir, extraction_identity)


def window_video_metadata(frames: WindowFrames) -> dict[str, Any]:
    """The metadata a Qwen3-VL processor needs to place these frames in time.

    Pass it as a **top-level** `video_metadata=` argument to `apply_chat_template`, not inside
    the video content dict. Measured on `Qwen3-VL-Embedding-2B`, four frames of the fixture:

        no metadata                        -> <0.0 seconds> <0.1 seconds>
        fps inside the content dict        -> <0.0 seconds> <0.1 seconds>   (accepted, ignored)
        video_metadata inside the content  -> <0.0 seconds> <0.1 seconds>   (accepted, ignored)
        video_metadata= top level          -> <0.5 seconds> <2.5 seconds>   correct

    `fps` is the window's own sampling rate. `total_num_frames` is the count that exists on
    disk, never `window.frame_count` — reporting the plan would put the last frame at a time no
    frame was taken at.

    **`duration` is `total_num_frames / fps`, not the window's length**, and the difference is
    up to one frame period. `MCG-NJU/VideoChat3-4B` demands that identity in its own metadata
    type and refuses anything else — *"fps * duration must be equal to total_num_frames, but got
    5.6 != 6"* on a 1400 ms window at 4 fps. Reporting the window's 1.400 s there is not a
    rounding disagreement, it is a hard refusal, and the frames really do represent 6 slots of
    250 ms whatever the window's boundaries are.

    Nothing is given up on the other side. Measured on `Qwen3-VL-Embedding-2B`, both forms, two
    windows: identical prompt timestamps and **byte-identical** embeddings —

        4162 ms @ 1 fps, 4 frames   duration 4.1620 vs 4.0000   stamps (0.5, 2.5) both
        1400 ms @ 4 fps, 6 frames   duration 1.4000 vs 1.5000   stamps (0.2, 1.0) both

    so the field is inert for the model that was already reading it and required by the one
    added next. D-056.
    """
    window = frames.window
    return {
        "fps": window.fps,
        "duration": frames.count / window.fps,
        "total_num_frames": frames.count,
    }


def load_window_images(frames: WindowFrames, processor: Any | None = None) -> list[Any]:
    """`frames` as decoded RGB images, which is the only form the processor accepts.

    Measured against `Qwen3-VL-Embedding-2B`'s processor, same frames three ways:

        ["C:/…/f0001.jpg", …]         ValueError: Sampling frames from a list of images is
                                      not supported! Set `do_sample_frames=False`
                                      — and setting it does not help
        ["file://C:/…/f0001.jpg", …]  ValueError: Incorrect image source. Must be a valid URL
        [PIL.Image, …]                accepted

    Both refusals are loud, which is the one merciful thing about this path. Pillow is imported
    here rather than at module scope so the rest of this module — the metadata and the timestamp
    guard, which is what the gate checks — imports on a machine without the `gpu` extra.
    """
    from PIL import Image

    images: list[Any] = []
    for path in frames.paths:
        with Image.open(path) as img:
            images.append(img.convert("RGB"))
    return images if processor is None else align_to_patch_grid(processor, images)


def align_to_patch_grid(processor: Any, images: list[Any]) -> list[Any]:
    """Snap `images` to the patch grid when the checkpoint expects the caller to have done it.

    `MCG-NJU/TimeLens2-4B` is the only §7 visual checkpoint shipping **`do_resize: false`**, which
    means its processor will not resize and its patch grid is computed by integer division. The
    fixture is 640x**360**, and 360 is not a multiple of `patch_size x merge_size` = 32, so the
    grid comes out 22 rows — 352 px — against a 360 px tensor:

        RuntimeError: shape '[1, 4, 2, 3, 11, 2, 16, 20, 2, 16]' is invalid for input of size
        5529600

    Loud, but it names a tensor shape rather than the cause, and the remedy is not guessable from
    it. The model card's own example resizes before the processor sees anything, via
    `process_vision_info`; this does the same with the checkpoint's own `smart_resize`, so the
    dimensions are the library's arithmetic rather than ours. Measured: 640x360 -> 640x352.

    A no-op for the three checkpoints that declare `do_resize: true` — they resize internally, and
    passing the processor everywhere means no adapter has to know which kind it has.
    """
    if getattr(processor.video_processor, "do_resize", True):
        return images
    from transformers.models.qwen3_vl.video_processing_qwen3_vl import smart_resize

    video = processor.video_processor
    width, height = images[0].size
    factor = video.patch_size * video.merge_size
    new_height, new_width = smart_resize(
        len(images),
        height,
        width,
        temporal_factor=video.temporal_patch_size,
        factor=factor,
        min_pixels=video.size["shortest_edge"],
        max_pixels=video.size["longest_edge"],
    )
    if (new_width, new_height) == (width, height):
        return images
    return [image.resize((new_width, new_height)) for image in images]


def video_content(images: Sequence[Any]) -> dict[str, Any]:
    """The `{"type": "video", ...}` content block for one window.

    One block with a list under `"video"`, never a list of separate image blocks: measured, a
    list of images embeds to one vector *per frame* and a video block embeds to one vector for
    the window. §7 excludes CLIP with the reason "Frame-averaging loses temporal structure —
    0.325 vs 0.75+ NDCG@10", so taking the per-frame shape and reducing it afterwards would
    rebuild, inside Stage 2, the thing §7 rejected — and the index would look identical.

    Takes the images rather than the `WindowFrames` so this stays free of Pillow; pass
    `load_window_images(frames)`.
    """
    if not images:
        raise VideoInputError("a video content block with no frames describes nothing")
    return {"type": "video", "video": list(images)}


def frames_seen_by_model(processor: Any, batch: Any) -> int | None:
    """How many frames the vision tower actually received, read off `video_grid_thw`.

    `None` for a batch with no video in it, which is `embed_text`'s case.

    This is the *artifact*, in M3.4's sense: `WindowFrames.count` is what we handed over, and
    `video_grid_thw` is what arrived. The two are not the same number, and until this function
    existed nothing anywhere reported the difference.
    """
    grid = batch.get("video_grid_thw") if hasattr(batch, "get") else None
    if grid is None or len(grid) == 0:
        return None
    temporal_patch = getattr(processor.video_processor, "temporal_patch_size", 1)
    return int(grid[0][0]) * int(temporal_patch)


def assert_frames_reached_model(processor: Any, batch: Any, frames: WindowFrames) -> int | None:
    """Refuse a batch in which the frames extracted are not the frames the model reads.

    Every §7 visual checkpoint here ships `do_sample_frames: true` with its own `fps` and
    `min_frames` in `video_preprocessor_config.json`, so the processor **re-samples** whatever it
    is handed. Measured on `Qwen3-VL-Embedding-2B` (declared `fps: 2`, `min_frames: 4`,
    `temporal_patch_size: 2`), reading the count back off `video_grid_thw`:

        extracted  fps    what the model saw
                6  4.0    4   two frames dropped   <- M5.2's shipped index
               64  4.0    32  half the window dropped
               12  3.0    8
                3  any    4   one frame duplicated
                5  2.0    6   one frame duplicated
                4  1.0    4   same
               64  1.0    64  same

    Two independent rules produce it. Above the declared rate the sampler asks for fewer frames
    than exist and takes a `linspace` subset. And any count that is not a whole number of
    temporal patches is padded by **repeating the last frame**, so an odd count gains a frame
    that was never filmed.

    Neither is visible downstream. The embedding is the right shape and the right norm, the
    timestamps are still computed from the rate we supplied — so `assert_timestamps_span_window`
    passes — and the vector simply describes fewer frames than the window claims. That is
    `extract_window_frames`'s own objection to a one-frame window, one layer further in: *"its
    embedding is indistinguishable from an honest window's"*.

    It also silently overrides §3 Stage 2's ceiling from the other side. A 16 s scene at 4 fps is
    64 frames, exactly the published setting, and the model sees 32.

    Returns:
        The frame count the model saw, so a caller can record it as evidence.

    Raises:
        VideoInputError: the model saw a different number of frames than were extracted.
    """
    seen = frames_seen_by_model(processor, batch)
    if seen is None or seen == frames.count:
        return seen
    declared = getattr(processor.video_processor, "fps", None)
    minimum = getattr(processor.video_processor, "min_frames", None)
    patch = getattr(processor.video_processor, "temporal_patch_size", 1)
    verb = "dropped" if seen < frames.count else "duplicated the last frame of"
    raise VideoInputError(
        f"{frames.window.window_id} was extracted as {frames.count} frames at "
        f"{frames.window.fps} fps and the model received {seen}: the processor {verb} "
        f"{abs(frames.count - seen)}. It asks for "
        f"max(min_frames={minimum}, fps={declared} x {frames.count}/{frames.window.fps}) frames, "
        f"caps that at what exists, and pads up to a whole {patch}-frame temporal patch. "
        f"Nothing downstream can see this — the embedding comes out the right shape either way. "
        f"To hand over exactly what is read, the count must be a multiple of {patch} **and** "
        f"either the rate must be at or below {declared} fps or the count at most {minimum}: "
        f"above the declared rate this checkpoint will not look at more than {minimum} frames of "
        f"a scene, however many are extracted."
    )


def window_batch(
    processor: Any,
    messages: Sequence[Any],
    frames: WindowFrames,
    *,
    add_generation_prompt: bool,
) -> Any:
    """Tokenise `messages` for one window, with both frame-placement guards applied.

    Three adapters put a window in front of a model — the Stage 2 embedder, the Stage 2 reranker
    and Stage 3 Path B's reader — and each was repeating the same call with the same two checks
    after it. Two of the three defects this module exists for were found by adding a check to one
    call site and discovering the others had never had it, so the call and its checks are one
    function: `video_metadata` at the top level (D-049), the timestamps read back off the decoded
    prompt (D-057), and the frame count read back off `video_grid_thw` (D-060).
    """
    batch = processor.apply_chat_template(
        messages,
        tokenize=True,
        add_generation_prompt=add_generation_prompt,
        return_dict=True,
        return_tensors="pt",
        video_metadata=[window_video_metadata(frames)],
    )
    assert_timestamps_span_window(processor.decode(batch["input_ids"][0]), frames)
    assert_frames_reached_model(processor, batch, frames)
    return batch


def prompt_timestamps(prompt_text: str) -> tuple[float, ...]:
    """Every `<N seconds>` marker the chat template wrote, in order.

    This is the *artifact*: what the model is actually told about time, read back out of the
    tokenised prompt rather than inferred from the arguments that were passed.
    """
    return tuple(float(match) for match in TIMESTAMP_TOKEN.findall(prompt_text))


def assert_timestamps_span_window(prompt_text: str, frames: WindowFrames) -> tuple[float, ...]:
    """Refuse a prompt that places this window's frames outside the window.

    Checked on the decoded prompt, because every other layer accepts the wrong answer
    silently: the `fps` key is accepted and ignored, `video_metadata` in the content dict is
    accepted and ignored, and the tokenised ids are byte-identical either way. The timestamps
    are the only place the mistake becomes visible.

    Returns:
        The timestamps, once accepted, so a caller can record them as evidence.

    Raises:
        TimestampsOutsideWindow: no timestamps at all, some stamp lands outside the window, or
            the last one falls below `_last_stamp_floor` — the earliest a correct processor can
            place it, given the frames and the rate. The failing case is real and is the
            default: 0.0 and 0.1 seconds for a 4162 ms window.
    """
    stamps = prompt_timestamps(prompt_text)
    window = frames.window
    duration_s = window.duration_ms / 1000.0

    if not stamps:
        raise TimestampsOutsideWindow(
            f"the prompt for {window.window_id} carries no <N seconds> marker, so the model is "
            f"told nothing about when these frames happened."
        )
    if any(t < 0 or t > duration_s for t in stamps):
        raise TimestampsOutsideWindow(
            f"{window.window_id} spans {duration_s:.3f} s and the prompt stamps frames at "
            f"{list(stamps)} — outside the window."
        )

    if max(stamps) < _last_stamp_floor(frames):
        broken = max(stamps) * window.fps / _ASSUMED_FPS
        raise TimestampsOutsideWindow(
            f"{window.window_id} holds {frames.count} frames {window.fps} fps apart, so a "
            f"correct prompt cannot stamp the last group before "
            f"{_last_stamp_floor(frames):.3f} s — this one stamps it at {max(stamps):.3f} s. "
            f"That is what happens when video_metadata is not passed as a top-level argument: "
            f"the processor assumes {_ASSUMED_FPS:g} fps, which would put it near "
            f"{broken:.3f} s. Nothing downstream can see this."
        )
    return stamps
