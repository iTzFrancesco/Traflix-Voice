package it.traflix.voice

import java.net.HttpURLConnection
import java.net.URL

/**
 * Keeps the Groq TLS session warm while a dictation is recording, so the
 * upload does not pay for DNS, TCP and TLS setup after the stop tap.
 *
 * HttpURLConnection retains the socket in its keep-alive pool once the
 * response body has been read; issuing a tiny request against the same host
 * right before the upload makes the subsequent POST reuse that socket.
 */
internal object GroqCloudPrewarm {
  private const val BASE = "https://api.groq.com"
  private const val MODELS_PATH = "/openai/v1/models"

  fun warmUp() {
    runCatching {
      val connection = (URL(BASE + MODELS_PATH).openConnection() as HttpURLConnection).apply {
        requestMethod = "GET"
        connectTimeout = CONNECT_TIMEOUT_MS
        readTimeout = READ_TIMEOUT_MS
        doInput = true
        useCaches = false
        instanceFollowRedirects = false
      }
      try {
        // A 401 from the models endpoint is the expected answer without the
        // bearer token; we only need the TLS session, not the body.
        connection.responseCode
        connection.errorStream?.use { it.readBytes() }
      } finally {
        connection.disconnect()
      }
    }
  }

  private const val CONNECT_TIMEOUT_MS = 4_000
  private const val READ_TIMEOUT_MS = 4_000
}
