"""Run Essentia inference in its own Python environment."""

import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

if __name__ != "__main__":
    from .storage import atomic_write, cache_root

MODEL_URL = "https://essentia.upf.edu/models/"
GENRE_MODELS = (
    "feature-extractors/discogs-effnet/discogs-effnet-bs64-1.pb",
    "classification-heads/genre_discogs400/genre_discogs400-discogs-effnet-1.pb",
    "classification-heads/genre_discogs400/genre_discogs400-discogs-effnet-1.json",
)
ENERGY_MODELS = (
    "feature-extractors/musicnn/msd-musicnn-1.pb",
    "classification-heads/deam/deam-msd-musicnn-2.pb",
)
MODEL_HASHES = {
    "discogs-effnet-bs64-1.pb": "3ed9af50d5367c0b9c795b294b00e7599e4943244f4cbd376869f3bfc87721b1",
    "genre_discogs400-discogs-effnet-1.pb": "3885ba078a35249af94b8e5e4247689afac40deca4401a4bc888daf5a579c01c",
    "genre_discogs400-discogs-effnet-1.json": "2d367319d9b782ffa10f69abf0e805b3ac4e10899025e5bdbaceda3919b243e0",
    "msd-musicnn-1.pb": "cdea0722bcee7f731286843f2233e3aa69887bb5c3e2dce011eff55f38d04f3e",
    "deam-msd-musicnn-2.pb": "beb5eeb0909266eeb78b8d6bb1323b10829cf2fe55e3c01a13fa1846fa98b371",
}
SAMPLE_RATE = 16_000
RESULT_PREFIX = "wax-analysis:"
ANALYSIS_VERSION = 1  # Bump when sampling or score generation changes.


@dataclass(frozen=True)
class AudioAnalysis:
    scores: dict[str, float]
    energy_stars: int | None


def analysis_python() -> Path:
    override = os.environ.get("WAX_ESSENTIA_PYTHON")
    executable = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    python = Path(override).expanduser() if override else cache_root() / "essentia-venv" / executable
    if python.is_file() and os.access(python, os.X_OK):
        return python.absolute()
    if not override and find_spec("essentia") is not None:
        return Path(sys.executable)
    raise RuntimeError("Could not find the Essentia Python environment. See Audio analysis in the Wax README.")


def _checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _ensure_models(root: Path, models: tuple[str, ...]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for model in models:
        target = root / Path(model).name
        expected = MODEL_HASHES[target.name]
        if target.is_file() and _checksum(target) == expected:
            continue
        try:
            with TemporaryDirectory(prefix=".wax-model-", dir=root) as temp:
                staged = Path(temp) / target.name
                request = Request(MODEL_URL + model, headers={"User-Agent": "Wax DJ"})
                with urlopen(request, timeout=40) as response, staged.open("wb") as file:
                    shutil.copyfileobj(response, file)
                if _checksum(staged) != expected:
                    raise RuntimeError(f"Essentia model checksum did not match for {target.name}.")
                staged.replace(target)
        except OSError as exc:
            raise RuntimeError(f"Could not download {target.name} from Essentia. Try again once connected.") from exc


def analyze_audio(paths: list[Path], *, genre: bool, energy: bool) -> dict[Path, AudioAnalysis]:
    models = (GENRE_MODELS if genre else ()) + (ENERGY_MODELS if energy else ())
    version = json.dumps([ANALYSIS_VERSION, [MODEL_HASHES[Path(model).name] for model in models]]).encode()
    result_dir = cache_root() / "essentia-results"
    groups = defaultdict(list)
    for path in dict.fromkeys(path.resolve() for path in paths):
        groups[_checksum(path)].append(path)

    results = {}
    pending = {}
    for digest, files in groups.items():
        key = hashlib.sha256(version + digest.encode()).hexdigest()
        target = result_dir / f"{key}.json"
        try:
            cached = AudioAnalysis(**json.loads(target.read_bytes()))
            if not isinstance(cached.scores, dict) or (genre and not cached.scores):
                raise ValueError("Missing genre scores")
            if energy and cached.energy_stars not in (1, 2, 3, 4, 5):
                raise ValueError("Missing energy score")
        except (OSError, ValueError, TypeError):
            pending[digest] = target
        else:
            results.update(dict.fromkeys(files, cached))

    if pending:
        fresh = _run_models([groups[digest][0] for digest in pending], models, genre=genre, energy=energy)
        for digest, target in pending.items():
            first, *duplicates = groups[digest]
            analysis = fresh[first]
            for path in (first, *duplicates):
                if _checksum(path) != digest:
                    raise RuntimeError(f"Audio changed during Essentia analysis. Retry {path.name!r}.")
                results[path] = analysis
            if (not genre or analysis.scores) and (not energy or analysis.energy_stars is not None):
                with suppress(OSError):
                    result_dir.mkdir(parents=True, exist_ok=True)
                    atomic_write(target, json.dumps({"scores": analysis.scores, "energy_stars": analysis.energy_stars}).encode())
    return results


def _run_models(files: list[Path], models: tuple[str, ...], *, genre: bool, energy: bool) -> dict[Path, AudioAnalysis]:
    python = analysis_python()
    cache = (cache_root() / "essentia-models").absolute()
    _ensure_models(cache, models)
    request = {"files": [str(path) for path in files], "models": str(cache), "genre": genre, "energy": energy}
    env = dict(os.environ, TF_CPP_MIN_LOG_LEVEL="2", TF_NUM_INTEROP_THREADS="2", TF_NUM_INTRAOP_THREADS="2")
    try:
        result = subprocess.run(
            [str(python), "-I", str(Path(__file__).resolve())], input=json.dumps(request),
            text=True, stdout=subprocess.PIPE, stderr=None if sys.stderr.isatty() else subprocess.PIPE,
            env=env, check=True, timeout=90 + 60 * len(files),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Essentia audio analysis timed out. Try a smaller batch.") from exc
    except (subprocess.CalledProcessError, OSError) as exc:
        raise RuntimeError("Essentia audio analysis failed. Check the Essentia and tqdm installation in the Wax README.") from exc
    lines = [line.removeprefix(RESULT_PREFIX) for line in result.stdout.splitlines() if line.startswith(RESULT_PREFIX)]
    if len(lines) != 1:
        raise RuntimeError("Essentia did not return audio analysis results.")
    values = json.loads(lines[0])
    return {Path(path): AudioAnalysis(**analysis) for path, analysis in values.items()}


def energy_stars(arousal: float) -> int | None:
    if not math.isfinite(arousal):
        return None
    # DEAM uses arousal values from 1 to 9. Use five equal-width bands.
    return 1 + min(4, int((max(1.0, min(9.0, arousal)) - 1) * 5 / 8))


def _worker() -> None:
    from tqdm import tqdm

    request = json.load(sys.stdin)
    files = tqdm(request["files"], desc="Essentia audio analysis", unit="track", disable=None, dynamic_ncols=True)

    import essentia
    import essentia.standard as es
    import numpy as np

    essentia.log.infoActive = False
    essentia.log.warningActive = False
    root = Path(request["models"])
    models = {}
    if request["genre"]:
        embedding, weights, metadata = [root / Path(name).name for name in GENRE_MODELS]
        labels = json.loads(metadata.read_text())["classes"]
        models["genre"] = (
            es.TensorflowPredictEffnetDiscogs(graphFilename=str(embedding), output="PartitionedCall:1"),
            es.TensorflowPredict2D(graphFilename=str(weights), input="serving_default_model_Placeholder",
                                  output="PartitionedCall:0"),
        )
    if request["energy"]:
        embedding, weights = [root / Path(name).name for name in ENERGY_MODELS]
        models["energy"] = (
            es.TensorflowPredictMusiCNN(graphFilename=str(embedding), output="model/dense/BiasAdd"),
            es.TensorflowPredict2D(graphFilename=str(weights), output="model/Identity"),
        )
    results = {}
    for path in files:
        scores = {}
        stars = None
        try:
            audio = es.MonoLoader(filename=path, sampleRate=SAMPLE_RATE, resampleQuality=4)()
            if len(audio) >= 5 * SAMPLE_RATE and np.max(np.abs(audio)) > 0.0001:
                window = 24 * SAMPLE_RATE
                if len(audio) > 4 * window:
                    # Sample three wide sections to represent the track, with bounded inference time.
                    centers = (len(audio) // 4, len(audio) // 2, len(audio) * 3 // 4)
                    audio = np.concatenate([audio[center - window // 2:center + window // 2] for center in centers])
                if "genre" in models:
                    embedding_model, classifier = models["genre"]
                    predictions = classifier(embedding_model(audio))
                    if predictions.size and predictions.shape[1] == len(labels) and np.isfinite(predictions).all():
                        scores = dict(zip(labels, map(float, predictions.mean(axis=0))))
                if "energy" in models:
                    embedding_model, regressor = models["energy"]
                    predictions = regressor(embedding_model(audio))
                    if predictions.size and predictions.shape[1] == 2:
                        stars = energy_stars(float(np.percentile(predictions[:, 1], 75)))
        except (OSError, RuntimeError, ValueError):
            pass
        results[path] = {"scores": scores, "energy_stars": stars}
    print(RESULT_PREFIX + json.dumps(results))


if __name__ == "__main__":
    _worker()
