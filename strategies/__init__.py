from .base import BaseStrategy
from .nh_sniper import NHSniperStrategy
from .nh_hunter import NHHunterStrategy
from .one_d_rebound import OneDReboundStrategy
from .ma200_trend import MA200TrendStrategy
from .envelope import EnvelopeStrategy

STRATEGIES = {
    "NH-Hunter":   NHHunterStrategy,
    "NH-Sniper":   NHSniperStrategy,
    "1D-Rebound":  OneDReboundStrategy,
    "200D-Trend":  MA200TrendStrategy,
    "20D-Envelope": EnvelopeStrategy,
}

__all__ = [
    "BaseStrategy",
    "NHHunterStrategy",
    "NHSniperStrategy",
    "OneDReboundStrategy",
    "MA200TrendStrategy",
    "EnvelopeStrategy",
    "STRATEGIES",
]
