package it.traflix.voice

enum class RecordingMode {
  HOLD_TO_SPEAK,
  TOGGLE;

  companion object {
    fun fromStoredValue(value: String?): RecordingMode =
      if (value == HOLD_TO_SPEAK.name) HOLD_TO_SPEAK else TOGGLE
  }
}

enum class MicIndicatorState {
  IDLE,
  STARTING,
  RECORDING,
  PROCESSING,
  SUCCESS,
  WARNING,
  ERROR,
}

/** Single source of truth for the short feedback timings of the overlay and the keyboard. */
internal object VoiceFeedbackTiming {
  const val SUCCESS_DURATION_MS = 700L
  const val WARNING_DURATION_MS = 1_400L
  const val ERROR_DURATION_MS = 2_000L
  const val COLOR_TRANSITION_MS = 180L
  const val PRESS_RELEASE_MS = 120L

  fun transientDurationMs(state: MicIndicatorState): Long? = when (state) {
    MicIndicatorState.SUCCESS -> SUCCESS_DURATION_MS
    MicIndicatorState.WARNING -> WARNING_DURATION_MS
    MicIndicatorState.ERROR -> ERROR_DURATION_MS
    else -> null
  }
}
