from HftStraDemo import HftStraDemo


def create_strategy():
    return HftStraDemo(
        name="hft_if", code="CFFEX.IF.HOT", expsecs=5, offset=0, freq=10
    )
