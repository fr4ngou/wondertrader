import json

import pytest

from guanheng_app.qmt_market import market_metadata, protocol_directory


def test_pair_can_supply_market_profile_with_separate_backtest_stubs(tmp_path):
    pair = tmp_path / "pair"
    pair.mkdir()
    bundled = pair / "sdk"
    bundled.mkdir()
    built = tmp_path / "generated"
    built.mkdir()
    profile = {"operations": ["GetSnapshot"], "calendar_coverage": {}}
    (pair / "proxy.json").write_text(json.dumps({"channel": {"profile": profile}}))

    assert market_metadata(pair, "", "") == (bundled, profile)
    assert market_metadata(pair, built, "") == (built, profile)
    assert protocol_directory(pair, "") == bundled
    published = tmp_path / "capabilities.json"
    published.write_text(json.dumps(profile))
    assert market_metadata("", built, published) == (built, profile)
    with pytest.raises(ValueError):
        market_metadata("", built, "")
    with pytest.raises(ValueError):
        market_metadata(pair, "", published)
