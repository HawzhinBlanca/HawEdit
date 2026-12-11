"""M0.7 — the ASR adapter boundary and the throughput half of §8.1.

    real-time factor measured on hawapc01 · VRAM · long-audio failure rate

§3 Stage 1 is emphatic about the trap here: Meta's published RTF (0.003 for CTC-3B, 0.092
for LLM-7B) is "batch=1, 30 s audio, BF16, on an A100. Do not derive wall-clock promises for
hawapc01 from them." A throughput number without the hardware it was measured on is not a
weaker number, it is a wrong one — so `Hardware` is required, not optional, and comparing
measurements across hardware is refused.

The real adapters need GPUs this container does not have (M0.11, BLOCKED.md #2). What is
built and tested here is the boundary they plug into, and every measurement records the
adapter class that produced it so a run driven by a test double can never be mistaken for a
run on real weights.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
import wave
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from hawedit.asr import (
    CHAMPION_ADAPTER_ENV,
    CHAMPION_CHECKPOINT_ENV,
    LONG_AUDIO_THRESHOLD_S,
    AsrProductionFailure,
    ASRResult,
    ChampionUnavailable,
    Hardware,
    IncomparableHardware,
    MeasurementSession,
    OmniAsrAdapter,
    OmniAsrBackend,
    OmniAsrProducer,
    QwenSoraniValidator,
    SegmentTranscript,
    WslOmniAsrProducer,
    _assemble_canonical_transcript,
    _PreparedSpeechSegment,
    adapter_fingerprint,
    create_omni_asr_producer,
    long_audio_failure_rate,
    resolve_champion_adapter,
    resolve_champion_checkpoint,
    transcribe_prepared_segments,
    validate_adapter,
)
from hawedit.asr_worker import assert_gpu_headroom, run_request
from hawedit.corpus import Condition, CorpusItem, Dialect
from hawedit.forced_alignment import AlignmentInfeasible
from hawedit.omni_assets import (
    CANONICAL_CTC_CARD,
    CANONICAL_LLM_CARD,
    FusedCheckpointAsset,
    OmniAssetError,
)
from hawedit.registry import ModelEntry, ModelExcluded, ModelNotInRegistry
from hawedit.transcripts import (
    AsrProvenance,
    RawTranscript,
    RejectedValidatorCorrection,
    TranscriptStore,
    Word,
)

HAWAPC01 = Hardware(host="hawapc01", accelerator="2x RTX 3090 Ti", notes="Threadripper 3990X")
AN_A100 = Hardware(host="a100-box", accelerator="A100")


def test_omni_backend_refuses_card_or_environment_overrides() -> None:
    backend = OmniAsrBackend()
    assert backend.llm_card == CANONICAL_LLM_CARD
    assert backend.ctc_card == CANONICAL_CTC_CARD
    with pytest.raises(OmniAssetError, match="environment-disabled"):
        OmniAsrBackend(llm_card="omniASR_LLM_7B_v2")


def test_omni_assets_are_hashed_before_the_pipeline_module_is_imported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class RefuseIntegrity:
        def __enter__(self) -> None:
            raise OmniAssetError("integrity sentinel")

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr("hawedit.asr.open_verified_omni_assets", RefuseIntegrity)
    with pytest.raises(OmniAssetError, match="integrity sentinel"):
        OmniAsrBackend()._load()


def test_wsl_runtime_refuses_a_legacy_ready_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runtime = tmp_path / "runtime"
    monkeypatch.setattr("hawedit.asr.configured_wsl_runtime", lambda: runtime)
    producer = WslOmniAsrProducer()
    with pytest.raises(RuntimeError, match="runtime receipt is invalid"):
        producer._runtime()


def test_wsl_producer_loads_the_receipt_from_the_shared_configured_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runtime = (tmp_path / "runtime").absolute()
    receipt = SimpleNamespace(
        distro="Ubuntu",
        generation_root=tmp_path / "generation",
        source_root=tmp_path / "source",
    )
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("hawedit.asr.configured_wsl_runtime", lambda: runtime)

    def load_receipt(**kwargs: object) -> SimpleNamespace:
        calls.append(kwargs)
        return receipt

    monkeypatch.setattr("hawedit.asr.load_wsl_runtime_receipt", load_receipt)
    producer = WslOmniAsrProducer(distro="Ubuntu")
    monkeypatch.setattr(producer, "_wsl_path", lambda path: f"/wsl/{Path(path).name}")

    interpreter, source = producer._runtime()

    assert calls == [
        {
            "distro": "Ubuntu",
            "runtime_root": runtime,
            "executable": "wsl.exe",
        }
    ]
    assert interpreter == "/wsl/generation/bin/python"
    assert source == "/wsl/source"


def test_omni_loader_reads_only_held_verified_descriptors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    opened = tuple(
        SimpleNamespace(
            asset=SimpleNamespace(filename=filename),
            descriptor_path=Path(f"/proc/self/fd/{descriptor}"),
            file_uri=f"file:///held/{filename}",
        )
        for filename, descriptor in (
            ("omniASR-LLM-7B-v2.pt", 10),
            ("omniASR-CTC-3B-v2.pt", 11),
            ("omniASR_tokenizer_written_v2.model", 12),
        )
    )

    class HeldAssets:
        def __enter__(self) -> tuple[SimpleNamespace, ...]:
            events.append("descriptors-open")
            return opened

        def __exit__(self, *_args: object) -> None:
            events.append("descriptors-closed")

    class FakeCard:
        def __init__(self, name: str, metadata: dict[str, object]) -> None:
            self.name = name
            self.metadata = metadata

    loaded_uris: list[str] = []

    def load_model(card: FakeCard, **_kwargs: object) -> object:
        loaded_uris.append(str(card.metadata["checkpoint"]))
        events.append(f"model:{card.name}")
        return object()

    def load_tokenizer(card: FakeCard) -> object:
        loaded_uris.append(str(card.metadata["tokenizer"]))
        events.append("tokenizer")
        return object()

    class FakePipeline:
        def __init__(self, *, model_card: str | None, **_kwargs: object) -> None:
            assert model_card is None
            events.append("pipeline")

    fake_torch = ModuleType("torch")
    fake_torch.device = lambda value: value  # type: ignore[attr-defined]
    fake_torch.bfloat16 = object()  # type: ignore[attr-defined]
    fake_assets = ModuleType("fairseq2.assets")
    fake_assets.AssetCard = FakeCard  # type: ignore[attr-defined]
    fake_assets.get_asset_store = lambda: object()  # type: ignore[attr-defined]
    fake_tokenizer_hub = ModuleType("fairseq2.data.tokenizers.hub")
    fake_tokenizer_hub.load_tokenizer = load_tokenizer  # type: ignore[attr-defined]
    fake_model_hub = ModuleType("fairseq2.models.hub")
    fake_model_hub.load_model = load_model  # type: ignore[attr-defined]
    fake_pipeline = ModuleType("omnilingual_asr.models.inference.pipeline")
    fake_pipeline.ASRInferencePipeline = FakePipeline  # type: ignore[attr-defined]
    for name, module in {
        "torch": fake_torch,
        "fairseq2": ModuleType("fairseq2"),
        "fairseq2.assets": fake_assets,
        "fairseq2.data": ModuleType("fairseq2.data"),
        "fairseq2.data.tokenizers": ModuleType("fairseq2.data.tokenizers"),
        "fairseq2.data.tokenizers.hub": fake_tokenizer_hub,
        "fairseq2.models": ModuleType("fairseq2.models"),
        "fairseq2.models.hub": fake_model_hub,
        "omnilingual_asr": ModuleType("omnilingual_asr"),
        "omnilingual_asr.models": ModuleType("omnilingual_asr.models"),
        "omnilingual_asr.models.inference": ModuleType("omnilingual_asr.models.inference"),
        "omnilingual_asr.models.inference.pipeline": fake_pipeline,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr("hawedit.asr.open_verified_omni_assets", HeldAssets)
    monkeypatch.setattr("hawedit.asr.assert_omni_card_integrity", lambda: None)
    monkeypatch.setattr("hawedit.asr.freeze_fairseq2_asset_overrides", lambda: Path("private"))
    monkeypatch.setattr("hawedit.asr.assert_effective_omni_cards", lambda _store: None)

    pipelines = OmniAsrBackend()._load()
    assert len(pipelines) == 2
    assert loaded_uris == [
        "file:///held/omniASR_tokenizer_written_v2.model",
        "file:///held/omniASR-LLM-7B-v2.pt",
        "file:///held/omniASR-CTC-3B-v2.pt",
    ]
    assert events[0] == "descriptors-open"
    assert events[-1] == "descriptors-closed"
    assert events[-3:-1] == ["pipeline", "pipeline"]


class StubAdapter:
    """A test double. Named so it is obvious in any report it appears in."""

    def __init__(self, model_id: str = "omniASR_LLM_7B_v2", text: str = "ئەمە") -> None:
        self.model_id = model_id
        self._text = text

    def transcribe(self, audio_path: Path, duration_s: float) -> ASRResult:
        return ASRResult(text_raw=self._text)


class FailingAdapter(StubAdapter):
    def transcribe(self, audio_path: Path, duration_s: float) -> ASRResult:
        raise RuntimeError("model refused a 62 s input")


def an_item(item_id: str = "itm-001", duration_s: float = 30.0) -> CorpusItem:
    return CorpusItem(
        item_id=item_id,
        audio_path=f"audio/{item_id}.wav",
        reference_ckb="ئەمە زۆر باشە",
        dialect=Dialect.HEWLER,
        conditions=frozenset({Condition.FORMAL_NEWS}),
        duration_s=duration_s,
    )


class FakeClock:
    def __init__(self, step: float) -> None:
        self._now = 0.0
        self._step = step

    def __call__(self) -> float:
        now = self._now
        self._now += self._step
        return now


# --- the adapter boundary is the §7 boundary ------------------------------------------


def test_an_adapter_for_an_unregistered_model_is_refused() -> None:
    with pytest.raises(ModelNotInRegistry):
        validate_adapter(StubAdapter(model_id="openai/whisper-large-v3"))


def test_an_adapter_for_an_excluded_model_is_refused() -> None:
    with pytest.raises(ModelExcluded):
        validate_adapter(StubAdapter(model_id="RevgeAI/vekol-stt-ckb-small"))


def test_an_adapter_for_a_registered_model_is_accepted() -> None:
    assert validate_adapter(StubAdapter()).role == "canonical_asr"


# --- measurement ----------------------------------------------------------------------


def test_a_measurement_records_wall_clock_and_real_time_factor() -> None:
    session = MeasurementSession(hardware=HAWAPC01, clock=FakeClock(step=3.0))
    measurement = session.measure(StubAdapter(), an_item(duration_s=30.0))
    assert measurement.wall_clock_s == pytest.approx(3.0)
    assert measurement.rtf == pytest.approx(0.1)


def test_a_measurement_names_the_adapter_that_produced_it() -> None:
    """A run driven by a test double must be self-evident in the report."""
    session = MeasurementSession(hardware=HAWAPC01, clock=FakeClock(step=1.0))
    assert session.measure(StubAdapter(), an_item()).adapter_impl == "test_asr.StubAdapter", (
        "the adapter must be identified by module too — a bare class name is forgeable"
    )


def test_a_failing_adapter_is_recorded_not_raised() -> None:
    """§8.1 measures a long-audio *failure rate*, so failure is data, not an abort."""
    session = MeasurementSession(hardware=HAWAPC01, clock=FakeClock(step=1.0))
    measurement = session.measure(FailingAdapter(), an_item(duration_s=62.0))
    assert measurement.failed
    assert measurement.result is None
    assert "62 s" in (measurement.error or "")


def test_vram_is_none_without_a_probe_never_zero() -> None:
    """Zero VRAM would read as a measured result. This ran on a box with no GPU."""
    session = MeasurementSession(hardware=HAWAPC01, clock=FakeClock(step=1.0))
    assert session.measure(StubAdapter(), an_item()).peak_vram_bytes is None


def test_vram_comes_from_the_probe_when_one_is_supplied() -> None:
    session = MeasurementSession(
        hardware=HAWAPC01, clock=FakeClock(step=1.0), vram_probe=lambda: 17 * 1024**3
    )
    assert session.measure(StubAdapter(), an_item()).peak_vram_bytes == 17 * 1024**3


# --- hardware provenance --------------------------------------------------------------


def test_hardware_must_be_named() -> None:
    with pytest.raises(ValueError, match="host"):
        Hardware(host="  ", accelerator="2x RTX 3090 Ti")


def test_measurements_from_different_hardware_refuse_to_be_compared() -> None:
    """§3 Stage 1: an A100 RTF is not a 3090 Ti RTF, and averaging them invents a number."""
    on_hawapc01 = MeasurementSession(hardware=HAWAPC01, clock=FakeClock(step=3.0)).measure(
        StubAdapter(), an_item()
    )
    on_a100 = MeasurementSession(hardware=AN_A100, clock=FakeClock(step=1.0)).measure(
        StubAdapter(), an_item()
    )
    with pytest.raises(IncomparableHardware, match="hawapc01"):
        long_audio_failure_rate([on_hawapc01, on_a100])


# --- long-audio failure rate ----------------------------------------------------------


def test_long_audio_threshold_is_the_omniasr_interface_limit() -> None:
    """§3 Stage 1: the 40 s ceiling is what VAD's 38 s max_speech_duration_s stays under."""
    assert LONG_AUDIO_THRESHOLD_S == 40.0


def test_long_audio_failure_rate_counts_only_long_items() -> None:
    session = MeasurementSession(hardware=HAWAPC01, clock=FakeClock(step=1.0))
    measurements = [
        session.measure(FailingAdapter(), an_item("short-fail", duration_s=10.0)),
        session.measure(FailingAdapter(), an_item("long-fail", duration_s=62.0)),
        session.measure(StubAdapter(), an_item("long-ok", duration_s=55.0)),
    ]
    assert long_audio_failure_rate(measurements) == pytest.approx(0.5)


def test_long_audio_failure_rate_is_none_when_nothing_was_long() -> None:
    """Unmeasured is not 0.0 — a corpus of 30 s clips says nothing about long-audio."""
    session = MeasurementSession(hardware=HAWAPC01, clock=FakeClock(step=1.0))
    measurements = [session.measure(StubAdapter(), an_item(duration_s=30.0))]
    assert long_audio_failure_rate(measurements) is None


def test_long_audio_failure_rate_of_an_empty_run_is_none() -> None:
    assert long_audio_failure_rate([]) is None


class FakeOmniBackend:
    def transcribe_segment(self, audio_path: Path, duration_s: float) -> SegmentTranscript:
        assert audio_path.exists()
        return SegmentTranscript(
            text_raw="کوردی.",
            ctc_text="کوردی.",
            words=(Word(w="کوردی.", start_ms=50, end_ms=500, conf=0.9),),
            mean_logprob=-0.1,
        )

    def align_segment(self, audio_path: Path, duration_s: float, text: str) -> SegmentTranscript:
        assert audio_path.exists()
        return SegmentTranscript(
            text_raw=text,
            ctc_text=text,
            words=(Word(w=text, start_ms=50, end_ms=500, conf=0.9),),
            mean_logprob=-0.1,
        )


def _write_pcm(path: Path, duration_s: float = 1.0) -> None:
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16_000)
        stream.writeframes(b"\0\0" * round(duration_s * 16_000))


def _write_requested_pcm(args: list[str]) -> None:
    duration_s = float(args[args.index("-t") + 1])
    _write_pcm(Path(args[-1]), duration_s)


def test_canonical_omni_adapter_is_runnable_by_the_real_benchmark(tmp_path: Path) -> None:
    audio = tmp_path / "clip.wav"
    _write_pcm(audio)
    result = OmniAsrAdapter(FakeOmniBackend()).transcribe(audio, 1.0)
    assert result.text_raw == "کوردی."
    assert result.words[0].w == "کوردی."


def test_llm_and_ctc_forwards_start_in_parallel() -> None:
    llm_started = threading.Event()
    ctc_started = threading.Event()

    class Llm:
        def transcribe(self, *_args: object, **_kwargs: object) -> list[str]:
            llm_started.set()
            assert ctc_started.wait(1), "CTC did not start while LLM was running"
            return ["کوردی."]

    class Backend(OmniAsrBackend):
        def _load(self) -> tuple[object, object]:
            return Llm(), object()

        def _transcribe_llm(self, pipeline: object, audio_path: Path) -> list[str]:
            # This test isolates forward scheduling; real completion admission is
            # covered by its own contracts and the actual-model probe.
            assert isinstance(pipeline, Llm)
            return pipeline.transcribe([str(audio_path)], lang=[self.language], batch_size=1)

        def _ctc_emissions(self, pipeline: object, audio_path: Path) -> tuple[object, int, str]:
            ctc_started.set()
            assert llm_started.wait(1), "LLM did not start while CTC was running"
            return object(), 10, "کوردی."

        def _align_emissions(
            self,
            pipeline: object,
            log_probs: object,
            frame_count: int,
            text: str,
            duration_s: float,
        ) -> tuple[Word, ...]:
            return (Word(text, 0, round(duration_s * 1_000), 0.9),)

    result = Backend().transcribe_segment(Path("segment.wav"), 1.0)
    assert result.text_raw == "کوردی."


def test_canonical_producer_runs_vad_segments_and_shifts_ctc_words(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        _write_requested_pcm(args)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr("hawedit.asr.subprocess.run", fake_run)
    producer = OmniAsrProducer(FakeOmniBackend())
    transcript = producer.transcribe(
        "media",
        tmp_path / "audio.wav",
        (
            SimpleNamespace(start_ms=1_000, end_ms=2_000),
            SimpleNamespace(start_ms=3_000, end_ms=4_000),
        ),
        tmp_path / "stage1",
        ffmpeg=tmp_path / "ffmpeg",
    )
    assert transcript.text_ckb == "کوردی.\nکوردی."
    assert [(word.start_ms, word.end_ms) for word in transcript.words] == [
        (1_050, 1_500),
        (3_050, 3_500),
    ]
    assert transcript.asr.canonical == "omniASR_LLM_7B_v2"
    assert transcript.asr.aligner == "ctc_viterbi"


def test_canonical_producer_scales_alignment_to_the_emitted_pcm_not_vad_overshoot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    observed_durations: list[float] = []

    class DurationBackend(FakeOmniBackend):
        def transcribe_segment(self, audio_path: Path, duration_s: float) -> SegmentTranscript:
            observed_durations.append(duration_s)
            end_ms = round(duration_s * 1_000)
            return SegmentTranscript(
                text_raw="کوردی.",
                ctc_text="کوردی.",
                words=(Word("کوردی.", 0, end_ms, 0.9),),
                mean_logprob=-0.1,
            )

    def shortened_cut(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        _write_pcm(Path(args[-1]), 0.982)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr("hawedit.asr.subprocess.run", shortened_cut)
    transcript = OmniAsrProducer(DurationBackend()).transcribe(
        "media",
        tmp_path / "audio.wav",
        (SimpleNamespace(start_ms=1_000, end_ms=2_000),),
        tmp_path / "stage1",
        ffmpeg=tmp_path / "ffmpeg",
    )
    assert observed_durations == [pytest.approx(0.982)]
    assert transcript.words[-1].end_ms == 1_982


def test_canonical_producer_refuses_an_empty_vad_result(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="no Stage 0 speech"):
        OmniAsrProducer(FakeOmniBackend()).transcribe(
            "media", tmp_path / "audio.wav", (), tmp_path / "stage1", ffmpeg=tmp_path / "ffmpeg"
        )


def test_wsl_worker_loads_one_backend_and_publishes_canonical_transcript(tmp_path: Path) -> None:
    segment = tmp_path / "speech-0000.wav"
    _write_pcm(segment)
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "media_id": "episode",
                "validator_model_dir": "unused-in-agreeing-control",
                "segments": [{"path": segment.name, "start_ms": 1_000, "end_ms": 2_000}],
            }
        ),
        encoding="utf-8",
    )
    output = tmp_path / "output.json"
    transcript = run_request(request, output, FakeOmniBackend())
    assert transcript.text_ckb == "کوردی."
    assert [(word.start_ms, word.end_ms) for word in transcript.words] == [(1_050, 1_500)]
    assert output.is_file()
    assert output.read_text(encoding="utf-8").endswith("\n")


def test_wsl_worker_rejects_a_segment_outside_the_shared_directory(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside.wav"
    _write_pcm(outside)
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "media_id": "episode",
                "validator_model_dir": "unused-in-agreeing-control",
                "segments": [{"path": "../outside.wav", "start_ms": 1_000, "end_ms": 2_000}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="escapes"):
        run_request(request, tmp_path / "output.json", FakeOmniBackend())


def test_windows_wsl_producer_cuts_locally_then_invokes_one_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    worker_calls: list[list[str]] = []
    path_calls: list[str] = []
    binding_active = False
    stage1 = tmp_path / "stage1"
    validator_dir = tmp_path / "validator"
    validator_dir.mkdir()

    class HostModelStore:
        @staticmethod
        def assert_available(_model_id: str) -> Path:
            pytest.fail("WSL validation must not require the qwen-asr loader on Windows")

        @staticmethod
        def path_for(entry: ModelEntry) -> Path:
            path_calls.append(entry.model_id)
            return validator_dir

    @contextmanager
    def verified(_model_id: str, selected: Path) -> Iterator[Path]:
        nonlocal binding_active
        assert selected == validator_dir
        binding_active = True
        try:
            yield selected.resolve()
        finally:
            binding_active = False

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if "wslpath" in args:
            return subprocess.CompletedProcess(args, 0, b"/mnt/c/shared\n", b"")
        if "hawedit.asr_worker" in args:
            assert binding_active, "the host lease must span the entire WSL worker"
            assert "PYTHONDONTWRITEBYTECODE=1" in args
            worker_calls.append(args)
            transcript = run_request(
                stage1 / "omni-asr-request.json",
                stage1 / "omni-asr-worker-output.json",
                FakeOmniBackend(),
            )
            assert transcript.media_id == "episode"
            return subprocess.CompletedProcess(args, 0, b"", b"")
        _write_requested_pcm(args)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr("hawedit.asr.subprocess.run", fake_run)
    monkeypatch.setattr("hawedit.asr.ModelStore", HostModelStore)
    monkeypatch.setattr("hawedit.asr.verified_checkpoint_access", verified)
    transcript = WslOmniAsrProducer(interpreter="/opt/hawedit/python").transcribe(
        "episode",
        tmp_path / "audio.wav",
        (SimpleNamespace(start_ms=1_000, end_ms=2_000),),
        stage1,
        ffmpeg=tmp_path / "ffmpeg",
    )
    assert transcript.words[0].start_ms == 1_050
    assert path_calls == [QwenSoraniValidator.model_id]
    assert len(worker_calls) == 1
    assert worker_calls[0][0] == "wsl.exe"
    assert "/opt/hawedit/python" in worker_calls[0]
    assert not binding_active


def test_wsl_worker_boundary_holds_a_real_host_lease_against_checkpoint_publication(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stage1 = tmp_path / "stage1"
    validator_dir = tmp_path / "validator"
    validator_dir.mkdir()
    marker = tmp_path / "writer-acquired.txt"
    writer: subprocess.Popen[bytes] | None = None
    writer_code = """
from pathlib import Path
import sys
from hawedit.models import checkpoint_publish_lock

with checkpoint_publish_lock(Path(sys.argv[1])):
    Path(sys.argv[2]).write_text("acquired", encoding="utf-8")
"""

    monkeypatch.setattr(
        "hawedit.models.ModelStore.verify_checkpoint",
        lambda *_args, **_kwargs: SimpleNamespace(),
    )

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal writer
        if "wslpath" in args:
            return subprocess.CompletedProcess(args, 0, b"/mnt/c/shared\n", b"")
        if "hawedit.asr_worker" in args:
            writer = subprocess.Popen(
                [sys.executable, "-c", writer_code, str(validator_dir), str(marker)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            threading.Event().wait(0.35)
            if writer.poll() is not None:
                stdout, stderr = writer.communicate()
                pytest.fail(
                    "checkpoint writer entered while the WSL boundary was active: "
                    f"stdout={stdout!r}, stderr={stderr!r}"
                )
            assert not marker.exists()
            run_request(
                stage1 / "omni-asr-request.json",
                stage1 / "omni-asr-worker-output.json",
                FakeOmniBackend(),
            )
            return subprocess.CompletedProcess(args, 0, b"", b"")
        _write_requested_pcm(args)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr("hawedit.asr.subprocess.run", fake_run)
    try:
        transcript = WslOmniAsrProducer(
            interpreter="/opt/hawedit/python", validator_model_dir=validator_dir
        ).transcribe(
            "episode",
            tmp_path / "audio.wav",
            (SimpleNamespace(start_ms=1_000, end_ms=2_000),),
            stage1,
            ffmpeg=tmp_path / "ffmpeg",
        )
        assert transcript.media_id == "episode"
        assert writer is not None
        assert writer.wait(timeout=10) == 0
        assert marker.read_text(encoding="utf-8") == "acquired"
    finally:
        if writer is not None and writer.poll() is None:
            writer.terminate()
            writer.wait(timeout=5)


class FakeValidator:
    model_id = "rzgar/qwen3-asr-sorani-kurdish-ckb-v1"

    def __init__(self, text: str = "ڕاستکراوە.") -> None:
        self.text = text
        self.calls: list[Path] = []

    def transcribe_segment(self, audio_path: Path, duration_s: float) -> str:
        self.calls.append(audio_path)
        return self.text


class RoutingBackend:
    def __init__(self, scores: tuple[float, ...], *, disagree_at: int | None = None) -> None:
        self.scores = scores
        self.disagree_at = disagree_at
        self.align_calls: list[tuple[Path, str]] = []

    @staticmethod
    def _index(audio_path: Path) -> int:
        return int(audio_path.stem.rsplit("-", 1)[1])

    def transcribe_segment(self, audio_path: Path, duration_s: float) -> SegmentTranscript:
        index = self._index(audio_path)
        text = f"دەقی{index}."
        ctc_text = "جیاواز." if index == self.disagree_at else text
        return SegmentTranscript(
            text_raw=text,
            ctc_text=ctc_text,
            words=(Word(text, 0, 500, 0.9),),
            mean_logprob=self.scores[index],
        )

    def align_segment(self, audio_path: Path, duration_s: float, text: str) -> SegmentTranscript:
        self.align_calls.append((audio_path, text))
        return SegmentTranscript(
            text_raw=text,
            ctc_text="جیاواز.",
            words=(Word(text, 10, 510, 0.8),),
            mean_logprob=-0.2,
        )


def _fake_ffmpeg(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
    _write_requested_pcm(args)
    return subprocess.CompletedProcess(args, 0, b"", b"")


def test_stage1_routes_the_bottom_quartile_to_the_real_validator_seam(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("hawedit.asr.subprocess.run", _fake_ffmpeg)
    backend = RoutingBackend((-0.1, -2.0, -0.2, -0.3))
    validator = FakeValidator()
    transcript = OmniAsrProducer(backend, validator).transcribe(
        "episode",
        tmp_path / "audio.wav",
        tuple(SimpleNamespace(start_ms=i * 1_000, end_ms=(i + 1) * 1_000) for i in range(4)),
        tmp_path / "stage1",
        ffmpeg=tmp_path / "ffmpeg",
    )
    assert transcript.text_ckb.splitlines() == ["دەقی0.", "ڕاستکراوە.", "دەقی2.", "دەقی3."]
    assert [path.name for path in validator.calls] == ["speech-0001.wav"]
    assert [(path.name, text) for path, text in backend.align_calls] == [
        ("speech-0001.wav", "ڕاستکراوە.")
    ]
    assert transcript.words[1].w == "ڕاستکراوە."
    assert transcript.words[1].start_ms == 1_010
    assert transcript.asr.validated_by == validator.model_id


def test_stage1_routes_material_disagreement_even_without_a_confidence_quartile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("hawedit.asr.subprocess.run", _fake_ffmpeg)
    backend = RoutingBackend((-0.1,), disagree_at=0)
    validator = FakeValidator()
    transcript = OmniAsrProducer(backend, validator).transcribe(
        "episode",
        tmp_path / "audio.wav",
        (SimpleNamespace(start_ms=0, end_ms=1_000),),
        tmp_path / "stage1",
        ffmpeg=tmp_path / "ffmpeg",
    )
    assert transcript.text_ckb == "ڕاستکراوە."
    assert len(validator.calls) == 1


def test_wsl_worker_applies_the_same_validator_routing_contract(tmp_path: Path) -> None:
    segment = tmp_path / "speech-0000.wav"
    _write_pcm(segment)
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "media_id": "episode",
                "validator_model_dir": "unused-with-injected-validator",
                "segments": [{"path": segment.name, "start_ms": 2_000, "end_ms": 3_000}],
            }
        ),
        encoding="utf-8",
    )
    backend = RoutingBackend((-0.1,), disagree_at=0)
    validator = FakeValidator()
    transcript = run_request(request, tmp_path / "output.json", backend, validator)
    assert transcript.text_ckb == "ڕاستکراوە."
    assert transcript.words[0].start_ms == 2_010
    assert transcript.asr.validated_by == validator.model_id


def test_wsl_worker_retains_canonical_alignment_when_validator_correction_is_infeasible(
    tmp_path: Path,
) -> None:
    """D-278 halts production; D-223's original aligned input remains diagnostic evidence."""

    class RefusingCorrectionAlignment(RoutingBackend):
        def align_segment(
            self, audio_path: Path, duration_s: float, text: str
        ) -> SegmentTranscript:
            raise AlignmentInfeasible("15 frames cannot emit 21 validator tokens")

    segment = tmp_path / "speech-0000.wav"
    _write_pcm(segment)
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "media_id": "episode",
                "validator_model_dir": "unused-with-injected-validator",
                "segments": [{"path": segment.name, "start_ms": 2_000, "end_ms": 3_000}],
            }
        ),
        encoding="utf-8",
    )
    backend = RefusingCorrectionAlignment((-0.1,), disagree_at=0)
    validator = FakeValidator()

    output = tmp_path / "output.json"
    with pytest.raises(AsrProductionFailure) as caught:
        run_request(request, output, backend, validator)
    assert not output.exists(), "a rejected correction must not publish production output"
    assert caught.value.stage == "validator alignment"
    transcript = _assemble_canonical_transcript(
        "episode",
        caught.value.diagnostic_results,
        caught.value.unaligned,
        rejected_validator_corrections=caught.value.rejected_validator_corrections,
    )

    assert transcript.words[0].start_ms == 2_000, "the original canonical alignment was lost"
    assert transcript.asr.validated_by is None, "a rejected correction did not produce text"
    assert transcript.unaligned == (), "canonical timed words exist, so this is not a speech gap"
    assert transcript.rejected_validator_corrections == (
        RejectedValidatorCorrection(
            start_ms=2_000,
            end_ms=3_000,
            validator=validator.model_id,
            reason="AlignmentInfeasible: 15 frames cannot emit 21 validator tokens",
        ),
    )
    diagnostic_store = TranscriptStore(tmp_path / "explicit-diagnostic")
    diagnostic_store.write_raw(transcript)
    persisted = diagnostic_store.read_raw("episode")
    assert persisted == transcript


def test_stage1_does_not_load_validator_weights_when_no_segment_is_selected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("hawedit.asr.subprocess.run", _fake_ffmpeg)
    backend = RoutingBackend((-0.1, -0.2, -0.3))
    transcript = OmniAsrProducer(backend).transcribe(
        "episode",
        tmp_path / "audio.wav",
        tuple(SimpleNamespace(start_ms=i * 1_000, end_ms=(i + 1) * 1_000) for i in range(3)),
        tmp_path / "stage1",
        ffmpeg=tmp_path / "ffmpeg",
    )
    assert transcript.asr.validated_by is None
    assert backend.align_calls == []


def test_qwen_validator_uses_the_official_loader_and_model_card_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import hawedit.asr as asr_module

    model_dir = tmp_path / "validator"
    model_dir.mkdir()
    verified_dir = tmp_path / "held-validator"
    verified_dir.mkdir()
    config = json.dumps({"model_type": "qwen3_asr"})
    (model_dir / "config.json").write_text(config, encoding="utf-8")
    (verified_dir / "config.json").write_text(config, encoding="utf-8")
    audio = tmp_path / "segment.wav"
    _write_pcm(audio)
    loaded: dict[str, object] = {}

    class Model:
        def transcribe(self, **kwargs: object) -> list[SimpleNamespace]:
            assert not lock_active
            loaded["transcribe"] = kwargs
            return [SimpleNamespace(text="سۆرانی.")]

    class Loader:
        @staticmethod
        def from_pretrained(path: str, **kwargs: object) -> Model:
            assert lock_active
            loaded["path"] = path
            loaded["kwargs"] = kwargs
            return Model()

    lock_active = False
    integrity_calls: list[tuple[str, Path]] = []

    @contextmanager
    def verified(model_id: str, path: Path) -> Iterator[Path]:
        nonlocal lock_active
        integrity_calls.append((model_id, path))
        lock_active = True
        try:
            yield verified_dir.resolve()
        finally:
            lock_active = False

    from hawedit.models import assert_transformers_config_safe as real_safe_config

    def safe_config(path: Path, allowed: object) -> None:
        assert lock_active
        real_safe_config(path, allowed)  # type: ignore[arg-type]

    def cuda_available() -> bool:
        assert lock_active
        return True

    torch = SimpleNamespace(bfloat16="bf16", cuda=SimpleNamespace(is_available=cuda_available))
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "qwen_asr", SimpleNamespace(Qwen3ASRModel=Loader))
    monkeypatch.setattr(asr_module, "verified_checkpoint_access", verified)
    monkeypatch.setattr(asr_module, "assert_transformers_config_safe", safe_config)
    validator = QwenSoraniValidator(model_dir)
    loaded_model = validator._load()
    assert isinstance(loaded_model, Model)
    assert loaded["path"] == str(verified_dir.resolve())
    assert loaded["kwargs"] == {
        "dtype": "bf16",
        "device_map": "cuda:1",
        "max_inference_batch_size": 1,
    }
    import numpy as np

    adapted = asr_module._qwen_audio_input(audio)
    assert isinstance(adapted, tuple)
    waveform, sample_rate = adapted
    assert sample_rate == 16_000
    assert waveform.dtype == np.float32
    assert waveform.shape == (16_000,)
    np.testing.assert_array_equal(waveform, np.zeros(16_000, dtype=np.float32))
    assert integrity_calls == [(validator.model_id, model_dir)]
    assert not lock_active
    from hawedit.asr_completion import DecodeIncomplete

    with pytest.raises(DecodeIncomplete):
        validator.transcribe_segment(audio, 1.0)
    assert "transcribe" not in loaded


def test_stage_1_defaults_to_gpu_1_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """D-331: LLM, CTC and validator all default to GPU 1; GPU 0 is never chosen silently."""
    for name in ("LLM", "CTC", "VALIDATOR"):
        monkeypatch.delenv(f"HAWEDIT_ASR_{name}_DEVICE", raising=False)
    backend = OmniAsrBackend()
    assert (backend.llm_device, backend.ctc_device) == ("cuda:1", "cuda:1")
    (tmp_path / "validator").mkdir()
    assert QwenSoraniValidator(tmp_path / "validator").device == "cuda:1"
    # An explicit operator choice is still honoured.
    monkeypatch.setenv("HAWEDIT_ASR_LLM_DEVICE", "cuda:0")
    assert OmniAsrBackend().llm_device == "cuda:0"


def test_qwen_validator_device_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_dir = tmp_path / "validator"
    model_dir.mkdir()
    monkeypatch.setenv("HAWEDIT_ASR_VALIDATOR_DEVICE", "cuda:0")
    validator = QwenSoraniValidator(model_dir)
    assert validator.device == "cuda:0"


def test_qwen_validator_integrity_failure_precedes_config_parse_and_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_dir = tmp_path / "validator"
    model_dir.mkdir()

    def refuse(*_args: object) -> None:
        raise RuntimeError("integrity sentinel")

    monkeypatch.setattr("hawedit.asr.verified_checkpoint_access", refuse)
    monkeypatch.setattr(
        "hawedit.asr.assert_transformers_config_safe",
        lambda *_args: pytest.fail("config parsed before checkpoint integrity"),
    )
    with pytest.raises(RuntimeError, match="integrity sentinel"):
        QwenSoraniValidator(model_dir)._load()


def test_qwen_validator_refuses_a_code_loading_config_before_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hawedit.models import UnsafeModelConfig

    model_dir = tmp_path / "validator"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(
        json.dumps(
            {
                "model_type": "qwen3_asr",
                "_attn_implementation_internal": "attacker/kernel",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "hawedit.asr.verified_checkpoint_access",
        lambda _model_id, path: nullcontext(path.resolve()),
    )
    with pytest.raises(UnsafeModelConfig, match="CVE-2026-4372"):
        QwenSoraniValidator(model_dir)._load()


def test_qwen_validator_uses_the_asr_model_type_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_dir = tmp_path / "validator"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(json.dumps({"model_type": "xclip"}), encoding="utf-8")
    monkeypatch.setattr(
        "hawedit.asr.verified_checkpoint_access",
        lambda _model_id, path: nullcontext(path.resolve()),
    )
    with pytest.raises(RuntimeError, match="unapproved"):
        QwenSoraniValidator(model_dir)._load()


def test_omni_runtime_selection_is_explicit() -> None:
    assert isinstance(create_omni_asr_producer("local"), OmniAsrProducer)
    assert isinstance(create_omni_asr_producer("wsl"), WslOmniAsrProducer)
    with pytest.raises(ValueError, match="auto, local, wsl"):
        create_omni_asr_producer("remote")


# --- D-135: one unalignable region used to discard a whole 38-minute run ---------------------


class _RefusingOnOneSegment:
    """Transcribes every region except the one whose audio is too short for its tokens.

    Mirrors what the real stack did on `ZAR38MinTest.mp4`: 547 regions cut, one 316 ms region
    produced 15 CTC frames for 15 tokens, and `AlignmentInfeasible` refused.
    """

    def __init__(self, failing_stem: str) -> None:
        self.failing_stem = failing_stem
        self.seen: list[str] = []

    def transcribe_segment(self, audio_path: Path, duration_s: float) -> SegmentTranscript:
        self.seen.append(audio_path.stem)
        if audio_path.stem == self.failing_stem:
            raise AlignmentInfeasible(
                "15 frames cannot emit 15 tokens: CTC needs at least 17 frames"
            )
        return SegmentTranscript(
            text_raw="کوردی.",
            ctc_text="کوردی.",
            words=(Word(w="کوردی.", start_ms=50, end_ms=500, conf=0.9),),
            mean_logprob=-0.1,
        )

    def align_segment(self, audio_path: Path, duration_s: float, text: str) -> SegmentTranscript:
        raise AssertionError("the region-preservation helper never realigns")


def _regions(tmp_path: Path, count: int) -> tuple[_PreparedSpeechSegment, ...]:
    prepared = []
    for index in range(count):
        path = tmp_path / f"speech-{index:04d}.wav"
        path.write_bytes(b"wav")
        prepared.append(_PreparedSpeechSegment(path, index * 1_000, index * 1_000 + 600))
    return tuple(prepared)


def test_one_unalignable_region_does_not_discard_the_others(tmp_path: Path) -> None:
    """Measured before the fix: the run raised and 38 minutes of Kurdish produced nothing.

    `AlignmentInfeasible` is correct — inventing a word boundary is what invariant #5 forbids —
    so the refusal stays and the blast radius shrinks to the one region. D-135.
    """
    prepared = _regions(tmp_path, 5)
    backend = _RefusingOnOneSegment("speech-0002")

    results, unaligned = transcribe_prepared_segments(backend, prepared)

    assert len(results) == 4, "the other four regions must still be transcribed"
    assert len(backend.seen) == 5, "the failure must not stop the loop"
    assert [gap.start_ms for gap in unaligned] == [2_000]
    assert "AlignmentInfeasible" in unaligned[0].reason
    assert "17 frames" in unaligned[0].reason, "the reason must survive into the record"


def test_the_written_transcript_says_which_speech_it_does_not_contain(tmp_path: Path) -> None:
    """Asserted on the artifact. A short transcript with no record of the gap is worse than the
    refusal it replaced: the client cannot tell missing speech from silence that was never there.
    """
    prepared = _regions(tmp_path, 3)
    results, unaligned = transcribe_prepared_segments(
        _RefusingOnOneSegment("speech-0001"), prepared
    )
    transcript = _assemble_canonical_transcript("zar38", results, unaligned)

    document = json.loads(transcript.to_json())
    assert document["unaligned"] == [
        {
            "start_ms": 1_000,
            "end_ms": 1_600,
            "reason": document["unaligned"][0]["reason"],
        }
    ]
    assert "AlignmentInfeasible" in document["unaligned"][0]["reason"]
    assert RawTranscript.from_json(transcript.to_json()) == transcript


def test_a_run_where_nothing_aligned_is_refused_rather_than_written_empty(tmp_path: Path) -> None:
    """The control on the other side. "Record failures and continue" must not become "write an
    empty transcript": a file with no words and no text is not a transcript, and it would sail
    past every downstream stage as though the media had no speech.
    """
    prepared = _regions(tmp_path, 2)

    class RefusingAlways:
        def transcribe_segment(self, audio_path: Path, duration_s: float) -> SegmentTranscript:
            raise AlignmentInfeasible("no frames at all")

        def align_segment(
            self, audio_path: Path, duration_s: float, text: str
        ) -> SegmentTranscript:
            raise AssertionError("no successfully transcribed segment can be realigned")

    results, unaligned = transcribe_prepared_segments(RefusingAlways(), prepared)
    assert results == ()
    with pytest.raises(RuntimeError, match="aligned none of 2 speech regions"):
        _assemble_canonical_transcript("zar38", results, unaligned)


def test_a_clean_run_records_no_gaps_at_all(tmp_path: Path) -> None:
    """The control. A helper that reported every region as unaligned would satisfy the tests
    above and quietly empty every transcript this project has ever produced.
    """
    prepared = _regions(tmp_path, 4)
    results, unaligned = transcribe_prepared_segments(FakeOmniBackend(), prepared)

    assert len(results) == 4
    assert unaligned == ()
    transcript = _assemble_canonical_transcript("zar38", results, unaligned)
    assert transcript.unaligned == ()
    assert json.loads(transcript.to_json())["unaligned"] == []


# --- D-144: §3's escalation rule ranks segments, and Stage 1 averaged them away ---------------


class _VaryingConfidence:
    """Each region comes back with its own log-probability, as the real models do."""

    def __init__(self, by_stem: dict[str, float]) -> None:
        self.by_stem = by_stem

    def transcribe_segment(self, audio_path: Path, duration_s: float) -> SegmentTranscript:
        return SegmentTranscript(
            text_raw="کوردی.",
            ctc_text="کوردی.",
            words=(Word(w="کوردی.", start_ms=50, end_ms=500, conf=0.9),),
            mean_logprob=self.by_stem[audio_path.stem],
        )

    def align_segment(self, audio_path: Path, duration_s: float, text: str) -> SegmentTranscript:
        raise AssertionError("the confidence-only backend must not be routed to validation")


def test_each_segments_own_confidence_survives_into_the_artifact(tmp_path: Path) -> None:
    """Measured on the real 38-minute run: 547 segments produced 547 log-probabilities and the
    artifact kept one number, `-6.523425833753913`.

    §3 Stage 1 escalates "any segment in the bottom log-probability quartile", and a quartile of an
    average is nothing — which is why `escalation.select_for_validation` had no caller anywhere in
    `src/`. Computed and discarded, not never computed. D-144.
    """
    prepared = _regions(tmp_path, 4)
    backend = _VaryingConfidence(
        {f"speech-{index:04d}": value for index, value in enumerate((-0.5, -9.0, -1.5, -3.0))}
    )
    results, unaligned = transcribe_prepared_segments(backend, prepared)
    transcript = _assemble_canonical_transcript("zar38", results, unaligned)

    document = json.loads(transcript.to_json())
    recorded = [entry["mean_logprob"] for entry in document["segment_confidence"]]
    assert recorded == [-0.5, -9.0, -1.5, -3.0], "the per-segment values were reordered or lost"
    assert [entry["start_ms"] for entry in document["segment_confidence"]] == [
        0,
        1_000,
        2_000,
        3_000,
    ]
    assert RawTranscript.from_json(transcript.to_json()) == transcript


def test_the_recorded_values_are_the_segments_own_not_the_average(tmp_path: Path) -> None:
    """The control, and the whole point of the change.

    A field that repeated `asr.mean_logprob` once per segment would satisfy a "the key exists" test
    and still make the bottom quartile uncomputable — every segment would tie. So this asserts the
    values *differ* from the aggregate and from each other.
    """
    prepared = _regions(tmp_path, 4)
    backend = _VaryingConfidence(
        {f"speech-{index:04d}": value for index, value in enumerate((-0.5, -9.0, -1.5, -3.0))}
    )
    results, unaligned = transcribe_prepared_segments(backend, prepared)
    transcript = _assemble_canonical_transcript("zar38", results, unaligned)

    aggregate = transcript.asr.mean_logprob
    assert aggregate is not None, "the aggregate is still reported"
    assert aggregate == pytest.approx(-3.5), "the aggregate is still the mean of the four"
    values = [entry.mean_logprob for entry in transcript.segment_confidence]
    assert len(set(values)) == 4, "the segments must not all report the same number"
    assert min(values) < aggregate < max(values), (
        "an aggregate that is not inside its own range means these are not the segments' values"
    )
    # the ranking §3 needs, which an average cannot express
    assert min(values, key=lambda value: value) == -9.0


def test_a_clean_run_still_reports_one_aggregate_as_before(tmp_path: Path) -> None:
    """The other control: adding the per-segment record must not change what was already there."""
    prepared = _regions(tmp_path, 3)
    results, unaligned = transcribe_prepared_segments(FakeOmniBackend(), prepared)
    transcript = _assemble_canonical_transcript("zar38", results, unaligned)

    assert transcript.asr.mean_logprob == pytest.approx(-0.1)
    assert len(transcript.segment_confidence) == 3
    assert all(entry.mean_logprob == pytest.approx(-0.1) for entry in transcript.segment_confidence)


def _adapter_bundle(root: Path, *, rank: int = 16, weights: bytes = b"lora") -> Path:
    """The three files a PEFT bundle carries. Contents are arbitrary; identity is not."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "adapter_config.json").write_text(
        json.dumps({"peft_type": "LORA", "r": rank, "target_modules": ["q_proj", "v_proj"]}),
        encoding="utf-8",
    )
    (root / "adapter_model.safetensors").write_bytes(weights)
    (root / "tokenizer.model").write_bytes(b"sentencepiece")
    return root


def test_an_adapted_run_does_not_file_its_transcript_under_the_base_model(tmp_path: Path) -> None:
    """§7's ledger reads `asr.canonical`, and an adapted decoder is not the stock one."""
    adapter = _adapter_bundle(tmp_path / "champion")
    prepared = _regions(tmp_path, 2)
    results, unaligned = transcribe_prepared_segments(FakeOmniBackend(), prepared)

    transcript = _assemble_canonical_transcript(
        "zar38", results, unaligned, adapter=OmniAsrBackend(lora_adapter=adapter).adapter_name
    )

    assert transcript.asr.adapter == f"lora:{adapter_fingerprint(adapter)}", (
        "an adapted transcript that records no adapter claims a provenance it does not have"
    )
    assert transcript.asr.canonical == "omniASR_LLM_7B_v2", (
        "the base model is still what §7 blesses; the adapter is recorded beside it, not inside"
    )


def test_an_unadapted_run_still_names_the_base_model_exactly(tmp_path: Path) -> None:
    """The control: the stock path's artifact must be unchanged by any of this."""
    prepared = _regions(tmp_path, 2)
    results, unaligned = transcribe_prepared_segments(FakeOmniBackend(), prepared)

    transcript = _assemble_canonical_transcript(
        "zar38", results, unaligned, adapter=OmniAsrBackend().adapter_name
    )

    assert transcript.asr.canonical == "omniASR_LLM_7B_v2"
    assert transcript.asr.adapter is None, "a stock run must not claim a fine-tune"
    assert WslOmniAsrProducer().model_identity is None, (
        "a stock WSL run must add nothing to the reuse key, or every stored transcript is orphaned"
    )


def test_an_adapted_producer_does_not_share_a_reuse_key_with_a_stock_one(tmp_path: Path) -> None:
    """The defect this exists for: both producers are the same class, so the class name alone
    made a 1,547 s champion run reuse the base run's words and report them as the champion's."""
    adapter = _adapter_bundle(tmp_path / "champion")

    stock = WslOmniAsrProducer()
    adapted = WslOmniAsrProducer(lora_adapter=adapter)

    assert type(stock).__qualname__ == type(adapted).__qualname__, (
        "if these ever stop sharing a class name this test is measuring nothing"
    )
    assert stock.model_identity != adapted.model_identity
    assert adapted.model_identity is not None


def test_retraining_the_same_shape_produces_a_different_reuse_key(tmp_path: Path) -> None:
    """Weights are hashed, not just the config: a retrain at the same rank is a different model."""
    first = _adapter_bundle(tmp_path / "run1", weights=b"weights-v1")
    second = _adapter_bundle(tmp_path / "run2", weights=b"weights-v2")

    assert adapter_fingerprint(first) != adapter_fingerprint(second)


def test_reattaching_the_same_weights_elsewhere_produces_a_different_reuse_key(
    tmp_path: Path,
) -> None:
    """And the config is hashed, not just the weights: same tensors, different attachment."""
    first = _adapter_bundle(tmp_path / "r16", rank=16, weights=b"same")
    second = _adapter_bundle(tmp_path / "r32", rank=32, weights=b"same")

    assert adapter_fingerprint(first) != adapter_fingerprint(second)


def test_the_same_bundle_keeps_one_identity_across_calls(tmp_path: Path) -> None:
    """The control for the two above: a fingerprint that never repeats would re-transcribe every
    run and no reuse would ever fire."""
    adapter = _adapter_bundle(tmp_path / "champion")

    assert adapter_fingerprint(adapter) == adapter_fingerprint(adapter)


def test_a_directory_that_is_not_an_adapter_bundle_is_refused_before_stage_0(
    tmp_path: Path,
) -> None:
    """Cheap and early, not 1,547 s later inside WSL."""
    empty = tmp_path / "not-an-adapter"
    empty.mkdir()

    with pytest.raises(FileNotFoundError, match="adapter_config.json"):
        create_omni_asr_producer("wsl", lora_adapter=empty)


def _capture_wsl_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stage1: Path,
    adapter: Path | None,
    *,
    fault: str | None = None,
    fused: Path | None = None,
) -> dict[str, Any]:
    """Run the producer with the worker faked, and return the request it wrote.

    The worker is not `run_request` here: an adapted request is *refused* when a backend is
    supplied, which is the point of the worker test below. This one is about what crosses the
    boundary, so it publishes a valid output directly and reads the request.
    """
    seen: list[dict[str, Any]] = []
    validator = tmp_path / "validator"
    validator.mkdir(exist_ok=True)

    class HostModelStore:
        @staticmethod
        def path_for(_entry: ModelEntry) -> Path:
            return validator

    @contextmanager
    def verified(_model_id: str, selected: Path) -> Iterator[Path]:
        assert selected == validator
        yield selected

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if "wslpath" in args:
            return subprocess.CompletedProcess(args, 0, b"/mnt/c/shared\n", b"")
        if "hawedit.asr_worker" in args:
            seen.append(json.loads((stage1 / "omni-asr-request.json").read_text(encoding="utf-8")))
            if fault == "drift":
                assert adapter is not None
                (adapter / "tokenizer.model").write_bytes(b"changed-during-worker")
            returned_identity = (
                "lora:" + "0" * 64 if fault == "foreign" else seen[-1].get("model_identity")
            )
            published = RawTranscript(
                media_id="zar38",
                text_ckb="کوردی.",
                words=(Word(w="کوردی.", start_ms=1_050, end_ms=1_500, conf=0.9),),
                asr=AsrProvenance(
                    canonical="omniASR_LLM_7B_v2", aligner="ctc_viterbi", adapter=returned_identity
                ),
            )
            (stage1 / "omni-asr-worker-output.json").write_text(
                published.to_json() + "\n", encoding="utf-8"
            )
            return subprocess.CompletedProcess(args, 0, b"", b"")
        _write_requested_pcm(args)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr("hawedit.asr.subprocess.run", fake_run)
    monkeypatch.setattr("hawedit.asr.ModelStore", HostModelStore)
    monkeypatch.setattr("hawedit.asr.verified_checkpoint_access", verified)
    WslOmniAsrProducer(
        interpreter="/opt/hawedit/python", lora_adapter=adapter, fused_checkpoint=fused
    ).transcribe(
        "zar38",
        tmp_path / "audio.wav",
        (SimpleNamespace(start_ms=1_000, end_ms=2_000),),
        stage1,
        ffmpeg=tmp_path / "ffmpeg",
    )
    assert seen, "the worker was never invoked"
    return seen[0]


def test_the_wsl_request_carries_the_adapter_across_the_boundary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The request is the only channel into WSL. If the adapter is not in it, the worker loads
    base weights and the transcript is published under the adapter's name anyway."""
    adapter = _adapter_bundle(tmp_path / "champion")

    request = _capture_wsl_request(monkeypatch, tmp_path, tmp_path / "stage1", adapter)

    assert request["lora_adapter"] == "/mnt/c/shared", (
        "the adapter did not reach the worker, so it would have run base weights"
    )


def test_the_wsl_request_carries_the_fused_checkpoint_across_the_boundary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """D-331: the fused champion crosses the same single channel under its own identity."""
    (tmp_path / "v12").mkdir()
    checkpoint = tmp_path / "v12" / "kurdish_omniasr_7b_v12_c750.pt"
    checkpoint.write_bytes(b"synthetic-fused-weights")
    digest = hashlib.sha256(b"synthetic-fused-weights").hexdigest()
    allowed = FusedCheckpointAsset("synthetic", checkpoint.name, 23, digest)
    monkeypatch.setattr("hawedit.omni_assets.FUSED_CHECKPOINT_ASSETS", (allowed,))

    request = _capture_wsl_request(
        monkeypatch, tmp_path, tmp_path / "stage1", None, fused=checkpoint
    )

    assert request["fused_checkpoint"] == "/mnt/c/shared"
    assert request["model_identity"] == f"fused:{digest}"
    assert "lora_adapter" not in request


def test_a_stock_wsl_request_contains_only_the_required_schema_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A stock request carries the mandatory validator path but no optional adapter key."""
    request = _capture_wsl_request(monkeypatch, tmp_path, tmp_path / "stage1", None)

    assert set(request) == {"schema_version", "media_id", "segments", "validator_model_dir"}
    assert "lora_adapter" not in request


def test_the_worker_refuses_an_adapter_it_would_have_ignored(tmp_path: Path) -> None:
    """A field read by nobody is silently wrong output. The worker takes a backend in tests, and
    a supplied backend cannot be adapted after the fact — so the request must stop rather than
    transcribe on base weights and publish under the adapter's name."""
    segment = tmp_path / "speech-0000.wav"
    _write_pcm(segment, 1.0)
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "media_id": "episode",
                "validator_model_dir": "unused-with-injected-backend",
                "segments": [{"path": segment.name, "start_ms": 1_000, "end_ms": 2_000}],
                "lora_adapter": "/home/ai/cortex_champion_model",
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="would be ignored"):
        run_request(request, tmp_path / "output.json", FakeOmniBackend())


def test_a_request_without_an_adapter_still_runs_the_supplied_backend(tmp_path: Path) -> None:
    """The control: the refusal above must not fire on every ordinary request."""
    segment = tmp_path / "speech-0000.wav"
    _write_pcm(segment, 1.0)
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "media_id": "episode",
                "validator_model_dir": "unused-with-injected-backend",
                "segments": [{"path": segment.name, "start_ms": 1_000, "end_ms": 2_000}],
            }
        ),
        encoding="utf-8",
    )

    transcript = run_request(request, tmp_path / "output.json", FakeOmniBackend())

    assert transcript.asr.canonical == "omniASR_LLM_7B_v2"


def test_only_the_decoder_is_adapted_never_the_timings(tmp_path: Path) -> None:
    """Kurdish invariant #5: every timing comes from CTC-3B's Viterbi path. An adapter that
    reached the CTC card or its tokenizer would put invented word boundaries in the canonical
    transcript, which is the one thing this stage may never do."""
    adapter = _adapter_bundle(tmp_path / "champion")

    adapted = OmniAsrBackend(lora_adapter=adapter)
    stock = OmniAsrBackend()

    assert adapted.ctc_card == stock.ctc_card
    assert adapted.ctc_device == stock.ctc_device
    assert adapted.llm_card == stock.llm_card, (
        "the adapter attaches to the canonical decoder; it does not select a different one"
    )


def test_an_adapter_and_a_supplied_backend_cannot_disagree(tmp_path: Path) -> None:
    """Two answers to "which weights run" is how the wrong one gets used silently."""
    adapter = _adapter_bundle(tmp_path / "champion")

    with pytest.raises(ValueError, match="not to both"):
        OmniAsrProducer(FakeOmniBackend(), lora_adapter=adapter)


def test_the_delivered_clip_sidecar_carries_the_adapter_too(tmp_path: Path) -> None:
    """`ClipTranscript.to_dict` names its fields one by one, so a new one is dropped unless it
    is added there — and that dict is what §2 ships. A clip that says stock weights read words
    an adapter read is the same wrong claim, one artifact further downstream."""
    from hawedit.clip import ClipTranscript

    adapter = _adapter_bundle(tmp_path / "champion")
    identity = OmniAsrBackend(lora_adapter=adapter).adapter_name
    clip = ClipTranscript(
        raw_ckb="کوردی.",
        norm_ckb="کوردی",
        en_aux=None,
        words=(Word(w="کوردی.", start_ms=0, end_ms=500, conf=0.9),),
        asr=AsrProvenance(canonical="omniASR_LLM_7B_v2", adapter=identity, aligner="ctc_viterbi"),
    )

    shipped = clip.to_dict()

    assert shipped["asr"]["adapter"] == identity
    assert ClipTranscript.from_dict(shipped).asr.adapter == identity, "it must survive a round trip"


# --- Champion Supremacy: the fine-tuned decoder is not optional ------------------------------


def test_a_missing_champion_is_a_hard_stop_not_a_fallback(tmp_path: Path) -> None:
    """The owner's canon, decided 2026-08-11 and marked FINAL: nothing may divert the champion.

    The incident behind it is 494 of 494 clips drafted by the wrong engine — a dataset that
    looked finished, whose mixed provenance poisoned every measurement taken from it. So an
    absent bundle raises; it never quietly returns `None` and lets the base decoder draft.
    """
    with pytest.raises(ChampionUnavailable) as caught:
        resolve_champion_adapter(candidates=(str(tmp_path / "nowhere"),), env={})

    message = str(caught.value)
    assert "nowhere" in message, "the refusal must name what it tried"
    assert CHAMPION_ADAPTER_ENV in message, "and how to point it at the bundle"
    assert "--stock-decoder" in message, "and how to ask for the base deliberately"


def test_a_half_bundle_is_not_a_champion(tmp_path: Path) -> None:
    """Config without weights is a directory, not a decoder.

    `adapter_fingerprint` covers config *and* weights so a retrain is a different model to every
    reader; accepting a bundle missing either would key reuse on an identity that cannot be
    computed.
    """
    half = tmp_path / "half"
    half.mkdir()
    (half / "adapter_config.json").write_text("{}", encoding="utf-8")

    with pytest.raises(ChampionUnavailable):
        resolve_champion_adapter(candidates=(str(half),), env={})


def test_the_environment_override_wins_over_the_defaults(tmp_path: Path) -> None:
    """A machine that keeps the bundle elsewhere must not have to edit the source."""
    bundle = tmp_path / "champion"
    bundle.mkdir()
    (bundle / "adapter_config.json").write_text("{}", encoding="utf-8")
    (bundle / "adapter_model.safetensors").write_bytes(b"\x00")

    found = resolve_champion_adapter(
        candidates=(str(tmp_path / "nowhere"),),
        env={CHAMPION_ADAPTER_ENV: str(bundle)},
    )
    assert found == bundle


def test_the_fused_champion_environment_selects_or_halts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-331: unset keeps the LoRA default; set means that checkpoint or an honest halt."""
    assert resolve_champion_checkpoint(env={}) is None
    assert resolve_champion_checkpoint(env={CHAMPION_CHECKPOINT_ENV: "  "}) is None
    (tmp_path / "v12").mkdir()
    checkpoint = tmp_path / "v12" / "v12.pt"
    checkpoint.write_bytes(b"fused")
    digest = hashlib.sha256(b"fused").hexdigest()
    selected = {CHAMPION_CHECKPOINT_ENV: str(checkpoint)}
    with pytest.raises(ChampionUnavailable, match="allowlist"):
        resolve_champion_checkpoint(env=selected)
    allowed = FusedCheckpointAsset("synthetic", "v12.pt", 5, digest)
    monkeypatch.setattr("hawedit.omni_assets.FUSED_CHECKPOINT_ASSETS", (allowed,))
    assert resolve_champion_checkpoint(env=selected) == checkpoint
    with pytest.raises(ChampionUnavailable, match="missing"):
        resolve_champion_checkpoint(env={CHAMPION_CHECKPOINT_ENV: str(tmp_path / "absent.pt")})


@pytest.mark.parametrize("adapted", [False, True])
def test_host_refuses_foreign_worker_adapter_provenance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, adapted: bool
) -> None:
    adapter = _adapter_bundle(tmp_path / "adapter") if adapted else None
    with pytest.raises(RuntimeError, match="adapter identity"):
        _capture_wsl_request(monkeypatch, tmp_path, tmp_path / "stage1", adapter, fault="foreign")
    assert (tmp_path / "stage1" / "omni-asr-worker-output.json").is_file()


def test_host_refuses_tokenizer_drift_during_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter = _adapter_bundle(tmp_path / "adapter")
    with pytest.raises(RuntimeError, match="adapter identity"):
        _capture_wsl_request(monkeypatch, tmp_path, tmp_path / "stage1", adapter, fault="drift")
    assert (adapter / "tokenizer.model").read_bytes() == b"changed-during-worker"


def test_changed_adapter_resume_preserves_prior_request_and_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter = _adapter_bundle(tmp_path / "adapter")
    stage1 = tmp_path / "stage1"
    _capture_wsl_request(monkeypatch, tmp_path, stage1, adapter)
    request = stage1 / "omni-asr-request.json"
    output = stage1 / "omni-asr-worker-output.json"
    before = (request.read_bytes(), output.read_bytes())
    (adapter / "tokenizer.model").write_bytes(b"new-tokenizer-revision")
    with pytest.raises(RuntimeError, match="different Stage 1 request") as refused:
        _capture_wsl_request(monkeypatch, tmp_path, stage1, adapter)
    message = str(refused.value)
    assert "adapter" in message
    assert "Preserve" in message
    assert "new work directory" in message
    assert "Delete" not in message
    assert (request.read_bytes(), output.read_bytes()) == before


@pytest.mark.parametrize("route", ["native", "worker"])
def test_producer_refuses_identity_drift_during_inference(tmp_path: Path, route: str) -> None:
    class ChangedBackend(FakeOmniBackend):
        adapter_name: str | None = None

        def transcribe_segment(self, audio_path: Path, duration_s: float) -> SegmentTranscript:
            result = super().transcribe_segment(audio_path, duration_s)
            self.adapter_name = "lora:" + "a" * 64
            return result

    audio = tmp_path / "speech.wav"
    _write_pcm(audio)
    output = tmp_path / "output.json"
    backend = ChangedBackend()
    if route == "native":
        with pytest.raises(RuntimeError, match="identity changed"):
            OmniAsrProducer(backend).transcribe(
                "probe", audio, (SimpleNamespace(start_ms=0, end_ms=1000),), tmp_path / "native"
            )
    else:
        request = tmp_path / "request.json"
        request.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "media_id": "probe",
                    "validator_model_dir": "unused-before-identity-refusal",
                    "segments": [{"path": audio.name, "start_ms": 0, "end_ms": 1000}],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="identity changed"):
            run_request(request, output, backend=backend)
    assert not output.exists()


def test_gpu_headroom_halts_naming_the_busy_gpu() -> None:
    """D-331: the :8000 server's ~14.6 GB on GPU 1 is an honest halt, never a divert."""
    gib = 1024**3
    seen: list[int] = []

    def busy(index: int) -> tuple[int, int]:
        seen.append(index)
        return (9 * gib, 24 * gib)

    with pytest.raises(RuntimeError, match=r"GPU 1 has 9\.0 of 24\.0 GiB free.*:8000"):
        assert_gpu_headroom(("cuda:1", "cuda:1"), busy, environ={})
    assert seen == [1], "each distinct device is checked once"
    assert_gpu_headroom(("cuda:1",), lambda index: (23 * gib, 24 * gib), environ={})
    assert_gpu_headroom(("cuda:1",), busy, environ={"HAWEDIT_ASR_MIN_FREE_GPU_GIB": "8"})
    assert_gpu_headroom(("cpu",), lambda index: pytest.fail("cpu has no GPU budget"), environ={})


def test_worker_checks_gpu_headroom_before_loading_the_real_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    segment = tmp_path / "speech-0000.wav"
    _write_pcm(segment, 1.0)
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "media_id": "episode",
                "validator_model_dir": "unused-before-inference",
                "segments": [{"path": segment.name, "start_ms": 1_000, "end_ms": 2_000}],
            }
        ),
        encoding="utf-8",
    )
    busy = SimpleNamespace(cuda=SimpleNamespace(mem_get_info=lambda index: (0, 24 * 1024**3)))
    monkeypatch.setitem(sys.modules, "torch", busy)
    monkeypatch.setattr(OmniAsrBackend, "_load", lambda self: pytest.fail("loaded on a busy GPU"))
    with pytest.raises(RuntimeError, match="GPU 1 has 0.0"):
        run_request(request, tmp_path / "output.json")
    assert not (tmp_path / "output.json").exists()


def test_align_emissions_uses_ctc_blank_zero_not_pad_idx() -> None:
    """OmniASR CTC-3B trains with CTC blank=0 even when SentencePiece pad_idx=1."""
    import torch

    # Vocab: 0=CTC blank, 1=<pad> (never emitted), 4='ئ', 5='ب'
    # Frames: 0..2 blank, 3..4 'ئ', 5..7 blank, 8..9 'ب'
    rows = []
    for f in range(10):
        row = [-12.0] * 6
        if f in (3, 4):
            row[4] = -0.05
        elif f in (8, 9):
            row[5] = -0.05
        else:
            row[0] = -0.05
        rows.append(row)
    log_probs = torch.tensor(rows, dtype=torch.float32)

    fake_pipe = SimpleNamespace(
        tokenizer=SimpleNamespace(
            vocab_info=SimpleNamespace(pad_idx=1, bos_idx=0, eos_idx=2),
        ),
        token_encoder=lambda surface: [4] if surface == "ئ" else [5],
    )
    backend = OmniAsrBackend()
    words = backend._align_emissions(fake_pipe, log_probs, 10, "ئ ب", 1.0)
    assert len(words) == 2
    assert words[0].start_ms == 300 and words[0].end_ms == 500
    assert words[1].start_ms == 800 and words[1].end_ms == 1000
    assert words[1].start_ms - words[0].end_ms == 300
    assert words[0].conf > 0.9 and words[1].conf > 0.9


def test_fast_whisper_bypasses_pyav_metadata_errors_on_canonical_pcm16_wav(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real 16 kHz mono PCM16 WAVs decode via stdlib wave so PyAV is never invoked."""
    from array import array

    import numpy as np

    from hawedit.asr import FastWhisperEnglishAsrBackend, _fast_whisper_audio_input

    wav_path = tmp_path / "en_16k_mono.wav"
    samples = array("h", [0, 16384, -32768, 32767] * 4_000)
    if sys.byteorder != "little":
        samples.byteswap()
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16_000)
        wf.writeframes(samples.tobytes())

    seen_inputs: list[Any] = []

    class _PyAvBrokenWhisperModel:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def transcribe(self, audio: Any, **_kwargs: Any) -> tuple[list[Any], Any]:
            seen_inputs.append(audio)
            if isinstance(audio, str):
                raise TypeError("open() got an unexpected keyword argument 'metadata_errors'")
            assert isinstance(audio, np.ndarray)
            assert audio.dtype == np.float32
            assert audio.shape == (16_000,)
            assert float(audio[0]) == 0.0
            assert float(audio[1]) == 0.5
            assert float(audio[2]) == -1.0
            assert float(audio[3]) == pytest.approx(32767.0 / 32768.0, rel=1e-5)
            seg = SimpleNamespace(
                text="hello world",
                avg_logprob=-0.12,
                words=[
                    SimpleNamespace(word=" hello", start=0.10, end=0.45, probability=0.95),
                    SimpleNamespace(word=" world", start=0.50, end=0.90, probability=0.92),
                ],
            )
            return [seg], SimpleNamespace(language="en")

    fake_fw = ModuleType("faster_whisper")
    fake_fw.WhisperModel = _PyAvBrokenWhisperModel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "faster_whisper", fake_fw)

    backend = FastWhisperEnglishAsrBackend(language="en")
    words = backend.transcribe_file(wav_path)
    assert [(w.w, w.start_ms, w.end_ms) for w in words] == [
        ("hello", 100, 450),
        ("world", 500, 900),
    ]
    assert len(seen_inputs) == 1
    assert isinstance(seen_inputs[0], np.ndarray)

    # Non-WAV stub fixtures still receive str(path) so mock-based tests stay intact.
    stub_path = tmp_path / "stub.wav"
    stub_path.write_bytes(b"wav")
    assert _fast_whisper_audio_input(stub_path) == str(stub_path)
