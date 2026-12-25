from typing import Any

from app.core.constants import DEFAULT_MINIMUM_RATING_FOR_THEME_BASED_MOVIE, DEFAULT_MINIMUM_RATING_FOR_THEME_BASED_TV


class RecommendationScoring:
    """
    Handles ranking, recency multipliers, and score normalization.
    """

    @staticmethod
    def bayesian_prior(mtype: str) -> float:
        """The mean rating a title with few votes is pulled towards."""
        if mtype in ("tv", "series"):
            return DEFAULT_MINIMUM_RATING_FOR_THEME_BASED_TV
        return DEFAULT_MINIMUM_RATING_FOR_THEME_BASED_MOVIE

    @staticmethod
    def weighted_rating(vote_avg: float | None, vote_count: int | None, C: float = 6.8, m: int = 150) -> float:
        """IMDb-style weighted rating on 0-10 scale."""
        try:
            R = float(vote_avg or 0.0)
            v = int(vote_count or 0)
        except Exception:
            R, v = 0.0, 0
        return ((v / (v + m)) * R) + ((m / (v + m)) * C)

    @staticmethod
    def normalize(value: float, min_v: float = 0.0, max_v: float = 10.0) -> float:
        """Normalize score to 0-1 range."""
        if max_v == min_v:
            return 0.0
        return max(0.0, min(1.0, (value - min_v) / (max_v - min_v)))

    @staticmethod
    def apply_quality_adjustments(score: float, wr: float, vote_count: int, popularity: float) -> float:
        """Apply simple quality boost for high-confidence items only."""

        # If item is extremely popular, give it a small boost to ensure it surfaces
        if popularity > 500.0 and wr > 7.5:
            return score * 1.05

        if vote_count >= 100 and wr >= 7.0 and popularity <= 100.0:
            # Good confidence and quality Strong boost
            return score * 1.10

        return score

    @staticmethod
    def calculate_final_score(
        item: dict[str, Any],
        profile: Any,
        scorer: Any,
        mtype: str,
    ) -> float:
        """
        Calculate final recommendation score combining profile similarity and quality.

        Args:
            item: Item dictionary with vote_average, vote_count, etc.
            profile: User taste profile
            scorer: ProfileScorer instance
            mtype: Media type (movie/tv) to determine minimum rating

        Returns:
            Final combined score (0-1 range)
        """
        # Score with profile
        profile_score = scorer.score_item(item, profile)

        # Calculate weighted rating
        wr = RecommendationScoring.weighted_rating(
            item.get("vote_average"),
            item.get("vote_count"),
            C=RecommendationScoring.bayesian_prior(mtype),
        )
        quality_score = RecommendationScoring.normalize(wr)

        # Simple weighted combination: profile match is primary, quality ensures no bad items
        base_score = (profile_score * 0.70) + (quality_score * 0.30)

        # light boost for high-confidence items (no penalties!)
        vote_count = item.get("vote_count", 0)
        popularity = item.get("popularity", 0)
        return RecommendationScoring.apply_quality_adjustments(base_score, wr, vote_count, popularity)
