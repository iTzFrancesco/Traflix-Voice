package it.traflix.voice

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class VoiceFeedbackTimingTest {
  @Test
  fun successConfirmationIsShortEnoughToAllowAnotherDictation() {
    assertEquals(700L, VoiceFeedbackTiming.SUCCESS_DURATION_MS)
  }

  @Test
  fun warningsAndErrorsStayReadableLongerThanSuccess() {
    val warning = VoiceFeedbackTiming.transientDurationMs(MicIndicatorState.WARNING)
    val error = VoiceFeedbackTiming.transientDurationMs(MicIndicatorState.ERROR)
    assertEquals(1_400L, warning)
    assertEquals(2_000L, error)
    assert(warning!! > VoiceFeedbackTiming.SUCCESS_DURATION_MS)
    assert(error!! > warning)
  }

  @Test
  fun recordingStatesHaveNoTransientReset() {
    assertNull(VoiceFeedbackTiming.transientDurationMs(MicIndicatorState.IDLE))
    assertNull(VoiceFeedbackTiming.transientDurationMs(MicIndicatorState.STARTING))
    assertNull(VoiceFeedbackTiming.transientDurationMs(MicIndicatorState.RECORDING))
    assertNull(VoiceFeedbackTiming.transientDurationMs(MicIndicatorState.PROCESSING))
  }

  @Test
  fun warningMapsToItsOwnRuntimeState() {
    assertEquals("warning", runtimeStateValue(MicIndicatorState.WARNING))
    assertEquals("result", runtimeStateValue(MicIndicatorState.SUCCESS))
    assertEquals("error", runtimeStateValue(MicIndicatorState.ERROR))
    assertEquals("listening", runtimeStateValue(MicIndicatorState.RECORDING))
  }
}
