"""Card M2-03: the embedding service.

The fake embedder is always tested. The real model is tested only where the `embeddings`
extra is installed (the Docker image, or `pip install -e ".[embeddings]"`); elsewhere those
tests are skipped, so CI and teammates without PyTorch still run everything else.
"""

import logging
import math
import re
import sys
import threading
import time
import tomllib
from pathlib import Path

import pytest

from app.config import Settings, get_settings
from app.shared import embeddings
from app.shared.embeddings import (
    EMBEDDING_DIMENSIONS,
    MAX_INPUT_TOKENS,
    MODEL_REVISION,
    FakeEmbedder,
    LocalEmbedder,
)

API = Path(__file__).resolve().parents[1]


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))  # vectors are unit length


def _is_unit(vector: list[float]) -> bool:
    return math.isclose(math.sqrt(sum(v * v for v in vector)), 1.0, rel_tol=1e-5)


@pytest.fixture
def use_embedder(monkeypatch):
    """Point get_embedder() at a given EMBEDDER setting, with fresh caches."""

    def choose(kind: str) -> None:
        monkeypatch.setenv("EMBEDDER", kind)
        get_settings.cache_clear()
        embeddings.reset_embedder()

    return choose


def test_dimensions_match_the_chunks_column():
    # The chunks.embedding column (card M2-01) is vector(384). Once both cards are merged,
    # compare with app.modules.sources.models.EMBEDDING_DIMENSIONS instead of the number.
    assert EMBEDDING_DIMENSIONS == 384


# Reproducibility: the same build always produces the same vectors


def _dockerfile() -> str:
    path = API / "Dockerfile"
    if not path.exists():
        pytest.skip("checks the repo; the image does not contain its own Dockerfile")
    return path.read_text(encoding="utf-8")


def test_dockerfile_pins_the_base_image_and_model_revision():
    dockerfile = _dockerfile()
    assert re.search(r"^FROM python:3\.12-slim@sha256:[0-9a-f]{64}$", dockerfile, re.M)
    assert f"revision='{MODEL_REVISION}'" in dockerfile
    assert re.fullmatch(r"[0-9a-f]{40}", MODEL_REVISION)
    assert dockerfile.count("&& pip check") == 2  # after the lock install and after the app
    # torch alone from the PyTorch index; everything else from PyPI only, all --no-deps.
    assert "--extra-index-url" not in dockerfile
    torch_step = re.search(
        r"pip install --no-cache-dir --no-deps -r torch\.txt \\\s+--index-url (\S+)", dockerfile
    )
    assert torch_step and torch_step.group(1) == "https://download.pytorch.org/whl/cpu"
    assert "grep '^torch==' requirements-lock.txt > torch.txt" in dockerfile
    assert "grep -v '^torch==' requirements-lock.txt > rest.txt" in dockerfile
    assert re.search(r"pip install --no-cache-dir --no-deps -r rest\.txt \\\n", dockerfile)


def _lock() -> dict[str, str]:
    path = API / "requirements-lock.txt"
    if not path.exists():
        pytest.skip("checks the repo")
    pins = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            name, sep, version = line.partition("==")
            assert sep, f"not an exact pin: {line}"
            pins[name.lower().replace("_", "-")] = version
    return pins


def test_every_declared_package_matches_the_lock():
    """The image installs the lock and nothing else, so every dependency in pyproject.toml (the
    app's own and the embeddings extra) must be in the lock at the same version."""
    lock = _lock()
    project = tomllib.loads((API / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    declared = project["dependencies"] + project["optional-dependencies"]["embeddings"]
    for requirement in declared:
        requirement = requirement.split(";")[0].strip()
        name, sep, version = requirement.partition("==")
        assert sep, f"not an exact pin in pyproject.toml: {requirement}"
        name = name.split("[")[0]
        assert name.lower().replace("_", "-") in lock, f"{name} is not in requirements-lock.txt"
    for requirement in declared:
        requirement = requirement.split(";")[0].strip()
        name, _, version = requirement.partition("==")
        locked = lock[name.split("[")[0].lower().replace("_", "-")]
        assert locked.split("+")[0] == version, f"{name}: extra {version}, lock {locked}"
    assert lock["torch"].endswith("+cpu")  # never the GPU build


# Fake embedder


def test_fake_is_deterministic_and_unit_length():
    fake = FakeEmbedder()
    first = fake.embed(["Q4 vendor payments are on hold"])
    assert first == fake.embed(["Q4 vendor payments are on hold"])
    assert len(first[0]) == EMBEDDING_DIMENSIONS
    assert _is_unit(first[0])


def test_fake_puts_texts_with_shared_words_closer():
    query, related, unrelated = FakeEmbedder().embed(
        ["vendor payments", "vendor payments are on hold", "deploy pipeline failed"]
    )
    assert _cosine(query, related) > _cosine(query, unrelated)


def test_fake_folds_plurals_and_handles_any_language():
    fake = FakeEmbedder()
    payment, payments = fake.embed(["payment", "payments"])
    assert _cosine(payment, payments) > 0.99
    japanese, chinese, accented, plain = fake.embed(["支払い 保留", "付款 延迟", "résumé", "r sum"])
    assert _cosine(japanese, chinese) < 0.9  # different words, different vectors
    assert _cosine(accented, plain) < 0.9  # "résumé" is one word, not "r" + "sum"


def test_fake_refuses_blank_text():
    fake = FakeEmbedder()
    assert fake.embed([]) == []
    with pytest.raises(ValueError):
        fake.embed(["fine", "   "])


def test_fake_has_its_own_model_id():
    assert FakeEmbedder().model_id == "fake-v2" != LocalEmbedder.model_id


def test_fake_token_count_errs_high():
    fake = FakeEmbedder()
    assert fake.count_tokens("three short words") >= 4  # 1.3 pieces per word, plus 10%
    assert fake.count_tokens("app/shared/embeddings.py:61") > fake.count_tokens("app shared")
    assert fake.count_tokens("日本語のテキスト" * 50) >= 400  # one per CJK character


# Text the real tokenizer cuts into many pieces, with its real counts (measured 2026-11-29).
HARD_TEXTS = {
    "b6589fc6ab0dc82cf12099d1c2d40ab994e8410c": 32,  # a commit SHA
    "rUZoL8g5ubbbPIa84yRnBUbHoWC8FJow": 20,  # base64
    "getVendorPaymentStatusById parseAnswerFromModelReply": 20,  # camelCase
    "123e4567-e89b-12d3-a456-426614174000": 25,  # a UUID
    "1234567890 98765.4321 3.14159265": 18,
    "internationalization": 3,
    # Other languages, measured 2026-11-29 (the fake used to give a third of these).
    "Платежи поставщикам приостановлены до конца квартала": 30,
    "Οι πληρωμές προμηθευτών αναστέλλονται μέχρι το τέλος": 41,
    "Tedarikçi ödemeleri çeyrek sonuna kadar askıya alındı": 26,
    "공급업체 결제는 분기 말까지 보류됩니다": 26,  # Korean: syllables split into sub-letters
}


def test_fake_token_count_rule():
    fake = FakeEmbedder()
    assert fake.count_tokens("the cat sat") == 5  # ceil(1.1 x 3 x 1.3)
    assert fake.count_tokens("internationalization") == 6  # ceil(1.1 x 20 / 4)
    assert fake.count_tokens("ab12cd34ef") == 10  # ceil(1.1 x 0.9 x 10)
    assert fake.count_tokens("日本語") == 7  # ceil(1.1 x (3 letters + 3 wide characters))
    assert fake.count_tokens("Привет") == 7  # ceil(1.1 x 6): non-ASCII words, one per letter


def test_fake_token_count_errs_high_for_codes_and_identifiers():
    fake = FakeEmbedder()
    for text, real in HARD_TEXTS.items():
        assert fake.count_tokens(text) >= real, text
    # Ordinary prose stays near the real count (15 real pieces here).
    prose = "The quarterly vendor payment review found three invoices on hold pending approval."
    assert 15 <= fake.count_tokens(prose) <= 25


def test_setting_picks_the_fake(use_embedder):
    use_embedder("fake")
    assert isinstance(embeddings.get_embedder(), FakeEmbedder)
    assert embeddings.get_embedder() is embeddings.get_embedder()  # created once


def test_simultaneous_first_calls_create_one_embedder(use_embedder, monkeypatch):
    use_embedder("fake")
    created = []

    class SlowFake(FakeEmbedder):
        def __init__(self) -> None:
            time.sleep(0.05)  # like loading a model
            created.append(self)

    monkeypatch.setattr(embeddings, "FakeEmbedder", SlowFake)
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(embeddings.get_embedder())) for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(created) == 1
    assert all(r is created[0] for r in results)


def test_embedder_setting_rejects_unknown_values_and_the_fake_in_production():
    with pytest.raises(ValueError):
        Settings(embedder="openai")
    with pytest.raises(ValueError, match="EMBEDDER=fake"):
        Settings(environment="production", embedder="fake", auth_mode="oidc")


class _Vectors:
    """Stands in for the numpy array encode() returns, so this test runs without numpy."""

    def __init__(self, count: int) -> None:
        self.count = count

    def tolist(self) -> list[list[float]]:
        return [[0.0] * EMBEDDING_DIMENSIONS for _ in range(self.count)]


def test_at_most_two_encodes_run_at_once():
    """Extra callers wait for a slot instead of each holding the model's working memory."""
    state = {"now": 0, "most": 0}
    lock = threading.Lock()

    class SlowModel:
        def encode(self, texts, **kwargs):
            with lock:
                state["now"] += 1
                state["most"] = max(state["most"], state["now"])
            time.sleep(0.05)
            with lock:
                state["now"] -= 1
            return _Vectors(len(texts))

    embedder = object.__new__(LocalEmbedder)
    embedder._model = SlowModel()
    embedder._batch_size = 32
    embedder.count_tokens = lambda text: 1
    threads = [threading.Thread(target=embedder.embed, args=(["x"],)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert state["most"] == 2


# Real model (skipped without the embeddings extra)


@pytest.fixture(scope="module")
def local() -> LocalEmbedder:
    pytest.importorskip("sentence_transformers", reason='needs pip install -e ".[embeddings]"')
    return LocalEmbedder()


def test_local_model_shape_and_unit_length(local: LocalEmbedder):
    vectors = local.embed(["first chunk", "second chunk"])
    assert len(vectors) == 2
    assert all(len(v) == EMBEDDING_DIMENSIONS and _is_unit(v) for v in vectors)
    assert local.embed([]) == []
    with pytest.raises(ValueError):
        local.embed([""])


def test_local_model_understands_meaning_not_just_words(local: LocalEmbedder):
    # No words in common with the related text, but the same meaning.
    query, related, unrelated = local.embed(
        [
            "Why are supplier invoices not being paid?",
            "Q4 vendor payments are on hold pending a compliance review.",
            "The deploy pipeline runs nightly at 2am.",
        ]
    )
    assert _cosine(query, related) > _cosine(query, unrelated) + 0.1


def test_local_model_is_deterministic(local: LocalEmbedder):
    a, b = local.embed(["same text"]), local.embed(["same text"])
    assert all(math.isclose(x, y, abs_tol=1e-6) for x, y in zip(a[0], b[0], strict=True))


def test_local_model_warns_when_input_is_cut_off(local: LocalEmbedder, caplog):
    long_text = "CONFIDENTIAL vendor payment details. " * 80
    assert local.count_tokens(long_text) > MAX_INPUT_TOKENS
    caplog.set_level(logging.WARNING)
    local.embed([long_text])
    [record] = [r for r in caplog.records if r.name == "app.shared.embeddings"]
    assert record.texts_cut == 1
    assert "CONFIDENTIAL" not in str(vars(record))


def test_setting_picks_the_local_model(use_embedder, local: LocalEmbedder, monkeypatch):
    use_embedder("local")
    monkeypatch.setattr(embeddings, "LocalEmbedder", lambda: local)  # don't load a second copy
    assert embeddings.get_embedder() is local


def test_local_model_gives_the_same_vectors_as_when_pinned(local: LocalEmbedder):
    """Golden values, recorded from the pinned image on 2026-11-22. If a package or the model
    revision changes the vectors, stored chunks stop being comparable: re-embed everything."""
    vector = local.embed(["hello world"])[0]
    expected = [-0.034477, 0.031023, 0.006735, 0.026109, -0.039362]
    assert all(math.isclose(v, e, abs_tol=1e-4) for v, e in zip(vector[:5], expected, strict=True))


def _timed_embedder(batch_seconds: float) -> LocalEmbedder:
    class SlowModel:
        def encode(self, texts, **kwargs):
            time.sleep(batch_seconds * math.ceil(len(texts) / 2))  # per batch of 2
            return _Vectors(len(texts))

    embedder = object.__new__(LocalEmbedder)
    embedder._model = SlowModel()
    embedder._batch_size = 2
    embedder.count_tokens = lambda text: 1
    return embedder


def test_a_query_never_waits_behind_long_ingestion_calls():
    """Two long calls (4 batches each) must leave a slot free: a one-text query waits for at
    most one batch, not for 8."""
    embedder = _timed_embedder(0.1)
    bulk = [threading.Thread(target=embedder.embed, args=(["x"] * 8,)) for _ in range(2)]
    for t in bulk:
        t.start()
    time.sleep(0.05)
    started = time.monotonic()
    embedder.embed(["query"])
    waited = time.monotonic() - started
    for t in bulk:
        t.join()
    assert waited < 0.35, f"the query waited {waited:.2f}s"


def test_a_long_call_returns_every_vector_in_order():
    embedder = object.__new__(LocalEmbedder)

    class Echo:
        def encode(self, texts, **kwargs):
            class V:
                def tolist(self_inner):
                    return [[float(t)] + [0.0] * (EMBEDDING_DIMENSIONS - 1) for t in texts]

            return V()

    embedder._model = Echo()
    embedder._batch_size = 3
    embedder.count_tokens = lambda text: 1
    texts = [str(i) for i in range(10)]
    assert [v[0] for v in embedder.embed(texts)] == [float(i) for i in range(10)]


@pytest.mark.parametrize("make", [FakeEmbedder, lambda: _timed_embedder(0)])
@pytest.mark.parametrize("text", ["vendor payments", ""])
def test_a_plain_string_is_refused(make, text):
    # The same in both embedders, the empty string included.
    with pytest.raises(TypeError, match="list of texts"):
        make().embed(text)


def test_count_tokens_matches_the_models_own_tokenizer(local: LocalEmbedder):
    texts = [*HARD_TEXTS, "Q4 vendor payments are on hold.", "日本語のテキスト", "a" * 3000]
    for text in texts:
        assert local.count_tokens(text) == len(local._model.tokenizer.tokenize(text)), text[:40]


def test_the_fake_count_is_an_upper_bound_of_the_real_one(local: LocalEmbedder):
    fake = FakeEmbedder()
    docs = (Path(__file__).resolve().parents[1] / "app").rglob("*.py")
    texts = [*HARD_TEXTS] + [p.read_text(encoding="utf-8")[:800] for p in docs]
    for text in texts:
        assert fake.count_tokens(text) >= local.count_tokens(text), text[:40]


def test_count_tokens_leaves_the_shared_tokenizer_alone(local: LocalEmbedder):
    """encode() relies on the shared tokenizer's truncation setting; tokenize() used to reset
    it. Deterministic: fails on the old count_tokens, passes when counting uses its own copy."""
    shared = local._model.tokenizer.backend_tokenizer
    before = shared.truncation
    shared.enable_truncation(7)
    try:
        assert local.count_tokens("vendor payment approval " * 10) == 30
        assert shared.truncation["max_length"] == 7
    finally:
        if before is None:
            shared.no_truncation()
        else:
            shared.enable_truncation(**before)


def test_counting_while_encoding_keeps_truncation(local: LocalEmbedder):
    """The race itself: counts on other threads while a long text is encoded. With the old
    count_tokens an untruncated input reached the model (a size-mismatch error) within the
    first encodes; the very short thread switch interval makes that interleaving likely."""
    long_text = "vendor payment approval " * 400
    want = local._encode([long_text])[0]
    errors: list[BaseException] = []
    stop = threading.Event()

    def encode():
        try:
            for _ in range(20):
                got = local._encode([long_text])[0]
                assert all(math.isclose(a, b, abs_tol=1e-6) for a, b in zip(got, want, strict=True))
        except BaseException as exc:  # noqa: BLE001 - any error fails the test below
            errors.append(exc)
        finally:
            stop.set()

    def count():
        while not stop.is_set():
            local.count_tokens("short query")

    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=encode)] + [
            threading.Thread(target=count) for _ in range(3)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        sys.setswitchinterval(old)
    assert errors == []
