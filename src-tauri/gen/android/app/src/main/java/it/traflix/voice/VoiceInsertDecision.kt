package it.traflix.voice

/** Pure decision about what a finished dictation should do with its text. */
internal enum class VoiceInsertOutcome {
  INSERTED,
  NO_TARGET,
  TARGET_CHANGED,
  SENSITIVE,
  FAILED,
}

internal object VoiceInsertDecision {
  /**
   * A missing editor is not an error any more: the transcript is saved and
   * offered through the clipboard, and the user gets a short warning.
   */
  fun resolve(
    targetless: Boolean,
    inserted: Boolean,
    sensitive: Boolean,
  ): VoiceInsertOutcome = when {
    inserted -> VoiceInsertOutcome.INSERTED
    sensitive -> VoiceInsertOutcome.SENSITIVE
    targetless -> VoiceInsertOutcome.NO_TARGET
    else -> VoiceInsertOutcome.TARGET_CHANGED
  }

  /** Text must never leave through the clipboard for a protected field. */
  fun copiesToClipboard(outcome: VoiceInsertOutcome): Boolean = when (outcome) {
    VoiceInsertOutcome.NO_TARGET, VoiceInsertOutcome.TARGET_CHANGED -> true
    else -> false
  }

  fun recoveryMessage(outcome: VoiceInsertOutcome, copied: Boolean): String? = when (outcome) {
    VoiceInsertOutcome.INSERTED -> null
    VoiceInsertOutcome.NO_TARGET -> if (copied) {
      "Casella di testo non rilevata · testo copiato e salvato in Cronologia"
    } else {
      "Casella di testo non rilevata · testo salvato in Cronologia"
    }
    VoiceInsertOutcome.TARGET_CHANGED -> if (copied) {
      "Casella di testo cambiata · testo copiato"
    } else {
      "Inserimento non riuscito. Usa la tastiera Traflix Voice."
    }
    VoiceInsertOutcome.SENSITIVE -> "Campo protetto · testo salvato in Cronologia"
    VoiceInsertOutcome.FAILED -> "Inserimento non riuscito. Usa la tastiera Traflix Voice."
  }
}
