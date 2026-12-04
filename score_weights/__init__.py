"""score_weights — S6-CAL-016 weight version registry (member-space platform).

Seam to other tickets (README):
  score_weights.ports.WeightsSource      <- health-score module (S2-CRM signals)
  score_weights.ports.WeightsSource      <- match module (S3-MATCH)
"""
from .reader import ActiveWeights, get_active_weights  # noqa: F401
