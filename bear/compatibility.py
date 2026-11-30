"""Named retrieval compatibility profiles and historical audit defaults.

Explicit restore_* fields override a profile. Old audit records without a
profile retain the per-field defaults used by the historical replay reader.
"""

from __future__ import annotations
from enum import Enum
from pydantic import BaseModel, model_validator


class CompatibilityProfile(str, Enum):
    CURRENT = "current"
    V0_4_0 = "0.4.0"
    V0_4_1 = "0.4.1"
    V0_4_2 = "0.4.2"
    V0_4_3 = "0.4.3"
    V0_4_4 = "0.4.4"
    LEGACY = "legacy"


RESTORE_FIELDS = (
    "restore_below_threshold",
    "restore_pool_by_k",
    "restore_unchecked_requires",
    "restore_ranked_resolution",
    "restore_removed_acting",
    "restore_ungated_pool",
    "restore_flat_backfill",
    "restore_dropped_rows",
    "restore_tie_order",
)


def profile_defaults(profile):
    """Fresh options for a validated profile; never mutable shared state."""
    profile = CompatibilityProfile(profile)
    enabled = set()
    if profile == CompatibilityProfile.LEGACY:
        enabled.update(RESTORE_FIELDS)
    elif profile == CompatibilityProfile.V0_4_0:
        enabled.update(
            ("restore_flat_backfill", "restore_dropped_rows", "restore_tie_order")
        )
    elif profile == CompatibilityProfile.V0_4_1:
        enabled.update(("restore_dropped_rows", "restore_tie_order"))
    return {name: name in enabled for name in RESTORE_FIELDS}


def replay_config(record):
    """Keep the audit format's per-field inference for missing switches.

    Writers serialize every resolved switch. A missing switch denotes an older
    writer even when a later tool has added profile metadata to that record.
    """
    profile = record.get("compatibility_profile", "legacy")
    CompatibilityProfile(profile)
    return {**profile_defaults("legacy"), "compatibility_profile": profile, **record}


class CompatibilityConfig(BaseModel):
    compatibility_profile: CompatibilityProfile = CompatibilityProfile.CURRENT

    @property
    def historical_retrieval(self) -> bool:
        """Historical profiles keep the former backend-specific salience path."""
        return self.compatibility_profile != CompatibilityProfile.CURRENT

    @model_validator(mode="before")
    @classmethod
    def apply_profile(cls, value):
        if isinstance(value, dict) and "compatibility_profile" in value:
            return {**profile_defaults(value["compatibility_profile"]), **value}
        return value

    # The old threshold behavior, kept to reproduce runs made before it was
    # fixed. When on, an instruction whose hard gates pass but which the
    # threshold set aside is put back by the required-tags backfill (step 3.5
    # of Retriever.retrieve) at a score of priority alone, which usually
    # ranks it first, so the threshold never filters a gated instruction.
    # Off, the threshold filters gated instructions as it does ungated ones.
    restore_below_threshold: bool = False
    # How many of the most similar instructions an ungated search ranks before
    # the cut. None means three times default_top_k, the pool the default k
    # always had. A call asking for more than the pool gets a pool of top_k.
    # Because the pool does not grow with k below that, the result for a
    # smaller k is a prefix of the result for a larger one.
    retrieval_pool: int | None = None
    # The old pool, kept to reproduce runs made before it was fixed. When on,
    # the pool is top_k * 3 (top_k * 2 on a metadata-filtering backend), so a
    # larger k searched a larger pool, and an instruction in the top 1 could
    # drop out of the top 2.
    restore_pool_by_k: bool = False
    # The old dependency handling, kept to reproduce runs made before it was
    # fixed. When on, an instruction added because another `requires` it is
    # not checked against conflicts_with or supersedes, so it can bring a
    # conflicting pair into the result. Off, added instructions are resolved
    # against everything already chosen, and their own requirements are added
    # in turn.
    restore_unchecked_requires: bool = False
    # The old resolution order, kept to reproduce runs made before it was
    # fixed. When on, conflicts_with and supersedes were resolved in the order
    # the search ranked the candidates, so which instructions survived could
    # depend on which was most similar. Off, they are resolved in a canonical
    # order (mandatory first, then priority descending, then id), so the
    # result depends only on which instructions were admitted.
    restore_ranked_resolution: bool = False
    # The old first pass, kept to reproduce runs made before it was fixed.
    # When on, an instruction already removed by a conflict or a supersedes
    # still applied its own conflicts_with and supersedes, so it could remove
    # others although it was gone itself. Off, a removed instruction is
    # skipped.
    restore_removed_acting: bool = False
    # The old ungated pool, kept to reproduce runs made before it was fixed.
    # When on, an ungated search pooled the most similar instructions whether
    # or not their gate could pass, so with a narrow context most of the pool
    # went to instructions the gate then rejected and admissible ones were
    # crowded out. Off, the pool holds the most similar instructions whose
    # gate passes.
    restore_ungated_pool: bool = False
    # The old backfill, kept to reproduce runs made before it was fixed. When
    # on, a gated instruction the search did not return at all (BM25 returns
    # no row that shares no term with the query) was added at a score of
    # priority / 100 whatever the threshold, so it outranked every matched
    # instruction scoring less. Off, it is scored as a row of similarity 0
    # would be. It is admitted only where its scope matches or the threshold
    # is at most 0, and it scores priority_weight * priority / 100.
    # restore_below_threshold implies it, since every run made before that
    # fix had this backfill too.
    restore_flat_backfill: bool = False
    # Rows a search does not return, treated as they were before 0.4.2, kept
    # to reproduce earlier runs. When on, BM25 returns no row that shares no
    # term with the query, and the backfill adds back only instructions with
    # required_tags. So under BM25 an instruction without them that shares
    # no term with the query is never admitted, though its scope matches and
    # a dense search would admit it. Off, BM25 returns every row, one that
    # shares no term at similarity 0, and the backfill covers every
    # instruction a search left out on a gated query or one for ALL.
    # restore_flat_backfill and restore_below_threshold imply it.
    restore_dropped_rows: bool = False
    # Exact ties ordered as before 0.4.2, kept to reproduce earlier runs.
    # When on, instructions with the same final score and priority keep the
    # order the backend returned them in, and the numpy and BM25 backends
    # pick which tied rows reach the pool however the numpy build orders
    # them, which differs between versions. So one query could rank
    # differently on two machines. Off, ties are broken by id, as resolution
    # breaks them, and those backends pick tied rows in a fixed order.
    restore_tie_order: bool = False
