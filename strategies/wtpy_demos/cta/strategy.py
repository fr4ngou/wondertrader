from DualThrust import StraDualThrust


def create_strategy():
    return StraDualThrust(
        name="dual_thrust_etf", code="SSE.ETF.510300", barCnt=50, period="m5",
        days=30, k1=0.1, k2=0.1, isForStk=True
    )
