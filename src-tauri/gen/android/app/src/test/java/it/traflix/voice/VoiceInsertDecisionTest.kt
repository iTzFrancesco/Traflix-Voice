package it.traflix.voice

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class VoiceInsertDecisionTest {
  @Test
  fun missingTargetIsNotTreatedAsAnError() {
    assertEquals(
      VoiceInsertOutcome.NO_TARGET,
      VoiceInsertDecision.resolve(targetless = true, inserted = false, sensitive = false),
    )
  }

  @Test
  fun missingTargetCopiesTheTextAndExplainsWhy() {
    val outcome = VoiceInsertDecision.resolve(targetless = true, inserted = false, sensitive = false)
    assertTrue(VoiceInsertDecision.copiesToClipboard(outcome))
    val message = VoiceInsertDecision.recoveryMessage(outcome, copied = true)
    assertTrue(message!!.contains("Casella di testo non rilevata"))
    assertTrue(message.contains("copiato"))
  }

  @Test
  fun missingTargetWithoutClipboardStillPointsToHistory() {
    val outcome = VoiceInsertOutcome.NO_TARGET
    val message = VoiceInsertDecision.recoveryMessage(outcome, copied = false)
    assertTrue(message!!.contains("Cronologia"))
  }

  @Test
  fun changedTargetFallsBackToTheClipboard() {
    val outcome = VoiceInsertDecision.resolve(targetless = false, inserted = false, sensitive = false)
    assertEquals(VoiceInsertOutcome.TARGET_CHANGED, outcome)
    assertTrue(VoiceInsertDecision.copiesToClipboard(outcome))
    assertTrue(VoiceInsertDecision.recoveryMessage(outcome, copied = true)!!.contains("cambiata"))
  }

  @Test
  fun sensitiveEditorNeverCopiesToTheClipboard() {
    val outcome = VoiceInsertDecision.resolve(targetless = false, inserted = false, sensitive = true)
    assertEquals(VoiceInsertOutcome.SENSITIVE, outcome)
    assertFalse(VoiceInsertDecision.copiesToClipboard(outcome))
    assertFalse(VoiceInsertDecision.copiesToClipboard(VoiceInsertOutcome.FAILED))
  }

  @Test
  fun insertedOutcomeHasNoRecoveryMessage() {
    val outcome = VoiceInsertDecision.resolve(targetless = true, inserted = true, sensitive = false)
    assertEquals(VoiceInsertOutcome.INSERTED, outcome)
    assertNull(VoiceInsertDecision.recoveryMessage(outcome, copied = false))
    assertFalse(VoiceInsertDecision.copiesToClipboard(outcome))
  }
}
