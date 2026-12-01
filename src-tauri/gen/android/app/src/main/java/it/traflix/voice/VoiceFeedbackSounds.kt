package it.traflix.voice

import android.content.Context
import android.media.AudioAttributes
import android.media.SoundPool
import android.util.Log

/**
 * Short start/stop cues shared by the accessibility overlay and the keyboard,
 * so both paths emit the same feedback at the same moment of the state change.
 */
internal class VoiceFeedbackSounds(private val context: Context, private val tag: String) {
  private val lock = Any()
  private val loaded = mutableSetOf<Int>()
  private var pool: SoundPool? = null
  private var startId = 0
  private var stopId = 0

  fun prepare() {
    release()
    runCatching {
      // Resolve the application context only here, never in a field initializer:
      // a Service can be constructed before Android attaches its base context.
      val appContext = context.applicationContext
      val soundPool = SoundPool.Builder()
        .setMaxStreams(MAX_STREAMS)
        .setAudioAttributes(
          AudioAttributes.Builder()
            .setUsage(AudioAttributes.USAGE_ASSISTANCE_ACCESSIBILITY)
            .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
            .build(),
        )
        .build()
      soundPool.setOnLoadCompleteListener { _, sampleId, status ->
        if (status == 0) {
          synchronized(lock) { loaded.add(sampleId) }
        }
      }
      pool = soundPool
      startId = soundPool.load(appContext, R.raw.start, 1)
      stopId = soundPool.load(appContext, R.raw.stop, 1)
    }.onFailure {
      Log.w(tag, "unable to initialise feedback sounds", it)
      release()
    }
  }

  fun playStart() = play(startId)

  fun playStop() = play(stopId)

  fun release() {
    runCatching { pool?.release() }
    pool = null
    startId = 0
    stopId = 0
    synchronized(lock) { loaded.clear() }
  }

  private fun play(soundId: Int) {
    if (soundId == 0) return
    val soundPool = pool ?: return
    val isLoaded = synchronized(lock) { loaded.contains(soundId) }
    if (!isLoaded) {
      Log.d(tag, "feedback sound not loaded yet sampleId=$soundId")
      return
    }
    soundPool.play(soundId, VOLUME, VOLUME, 1, 0, 1f)
  }

  private companion object {
    const val MAX_STREAMS = 2
    const val VOLUME = 0.52f
  }
}
