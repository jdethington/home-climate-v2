"""Reusable recommendation comparisons (issue #68, Module 4).

A comparison judges the same house, settings, season, forecast,
and National Weather Service (NWS) vetoes as the official
recommendation, but with a candidate set of sensor inputs. Only
the baseline ("Current") may drive alerts, flips, settings, or
the official verdict. Candidate state is deliberately separate:
each comparison keeps its own OPEN/CLOSED latch and direction.

Definitions live in code, not in a builder interface. If the
rules for a comparison change, give it a new stable ID instead
of rewriting the meaning of its stored snapshots.
"""

from dataclasses import dataclass

from recommendation import average_zone_samples
from seasonal import Conditions, Decision, decide


@dataclass(frozen=True)
class ComparisonDefinition:
    """One named baseline-versus-candidate experiment."""

    id: str
    title: str
    description: str
    baseline_label: str
    candidate_label: str
    candidate_kind: str


COMPARISONS = (
    ComparisonDefinition(
        id="current-vs-lacrosse-v1",
        title="Current vs With La Crosse",
        description=(
            "Today's ESP32 and ecobee recommendation compared with "
            "the same inputs plus fresh La Crosse temperature and "
            "humidity sensors. Thermostats, wind, pressure, and "
            "rain do not affect either verdict."
        ),
        baseline_label="Current",
        candidate_label="With La Crosse",
        candidate_kind="current_plus_lacrosse",
    ),
)


@dataclass(frozen=True)
class ComparisonResult:
    """One snapshot-ready comparison judgment."""

    definition: ComparisonDefinition
    baseline: Decision
    candidate: Decision
    baseline_indoor: object
    baseline_outdoor: object
    candidate_indoor: object
    candidate_outdoor: object


class ComparisonEngine:
    """Stateful candidate latches, isolated from the official one.

    Like the official seasonal latch, candidate state lives in
    memory and starts CLOSED after a restart. Stored snapshots
    keep the history; a restart never invents an OPEN candidate.
    """

    def __init__(self, definitions=COMPARISONS):
        self.definitions = tuple(definitions)
        self._state = {}

    def evaluate(
        self,
        definition,
        baseline,
        baseline_samples,
        candidate_samples,
        settings,
        season,
        forecast,
        now,
        dust_alert=None,
    ):
        """Judge one candidate beside an already-judged baseline.

        ``baseline_samples`` and ``candidate_samples`` are
        ``(indoor_samples, outdoor_samples)``. The caller builds
        candidate samples according to ``definition.candidate_kind``;
        this engine owns averaging, missing-data failure, season
        resets, and the candidate latch.
        """
        baseline_indoor = average_zone_samples(baseline_samples[0])
        baseline_outdoor = average_zone_samples(baseline_samples[1])
        candidate_indoor = average_zone_samples(candidate_samples[0])
        candidate_outdoor = average_zone_samples(candidate_samples[1])

        # Judge Side A from its own samples/latch, not official.
        previous_a = self._state.get(definition.id + ":a", {})
        state_a = previous_a.get("state", "CLOSED")
        direction_a = previous_a.get("direction")
        if season != previous_a.get("season"):
            state_a, direction_a = "CLOSED", None
        if baseline_indoor is None or baseline_outdoor is None:
            baseline = Decision(
                "CLOSED", None,
                ["staying closed: no fresh readings"])
        else:
            baseline = decide(
                settings, season,
                Conditions(
                    baseline_indoor.temp_c,
                    baseline_indoor.dewpoint_c,
                    baseline_outdoor.temp_c,
                    baseline_outdoor.dewpoint_c),
                forecast, now, state=state_a,
                direction=direction_a, dust_alert=dust_alert)
        self._state[definition.id + ":a"] = {
            "season": season, "state": baseline.state,
            "direction": baseline.direction}

        previous = self._state.get(definition.id, {})
        state = previous.get("state", "CLOSED")
        direction = previous.get("direction")
        if season != previous.get("season"):
            # Never carry an OPEN latch into a new season, matching
            # the official recommendation.
            state, direction = "CLOSED", None

        if candidate_indoor is None or candidate_outdoor is None:
            missing = "indoor" if candidate_indoor is None else "outdoor"
            prefix = "closing" if state == "OPEN" else "staying closed"
            candidate = Decision(
                "CLOSED",
                None,
                [f"{prefix}: no fresh {missing} readings"],
            )
        else:
            candidate = decide(
                settings,
                season,
                Conditions(
                    candidate_indoor.temp_c,
                    candidate_indoor.dewpoint_c,
                    candidate_outdoor.temp_c,
                    candidate_outdoor.dewpoint_c,
                ),
                forecast,
                now,
                state=state,
                direction=direction,
                dust_alert=dust_alert,
            )

        self._state[definition.id] = {
            "season": season,
            "state": candidate.state,
            "direction": candidate.direction,
        }
        return ComparisonResult(
            definition=definition,
            baseline=baseline,
            candidate=candidate,
            baseline_indoor=baseline_indoor,
            baseline_outdoor=baseline_outdoor,
            candidate_indoor=candidate_indoor,
            candidate_outdoor=candidate_outdoor,
        )
    