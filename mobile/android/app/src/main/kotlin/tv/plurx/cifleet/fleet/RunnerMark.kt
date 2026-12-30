package tv.plurx.cifleet.fleet

import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.model.RunnerState
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.Tone

val RunnerState.glyph: Glyph
    get() = when (this) {
        RunnerState.drainRequested -> Glyph.dashedRing
        RunnerState.drained -> Glyph.pause
        RunnerState.offline -> Glyph.slashed
        RunnerState.busy -> Glyph.dot
        RunnerState.idle -> Glyph.ring
    }

val RunnerState.tone: Tone
    get() = when (this) {
        RunnerState.drainRequested -> Tone.violet
        RunnerState.drained, RunnerState.offline -> Tone.neutral
        RunnerState.busy, RunnerState.idle -> Tone.blue
    }

/** The name shown: the collector's cloud host is the overflow pool, not a machine. */
val Attention.HostState.shown: String get() = if (cloud == true) "${name.uppercase()} overflow" else name
