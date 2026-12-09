import pytest

from app.oracle import sources


def test_wellbian_is_the_only_provider_and_stays_silent_until_it_is_wired_in(monkeypatch):
    assert sources.PROVIDER == "wellbian"
    monkeypatch.delenv("WELLBIAN_API_URL", raising=False)
    monkeypatch.delenv("WELLBIAN_API_KEY", raising=False)
    assert not sources.configured()
    with pytest.raises(sources.SourceNotReady, match="not configured"):
        sources.instrument_readings("earthquake", ["JP-17-204"], {})
    monkeypatch.setenv("WELLBIAN_API_URL", "https://example.invalid")
    monkeypatch.setenv("WELLBIAN_API_KEY", "k")
    with pytest.raises(sources.SourceNotReady, match="not written yet"):
        sources.instrument_readings("earthquake", ["JP-17-204"], {})
