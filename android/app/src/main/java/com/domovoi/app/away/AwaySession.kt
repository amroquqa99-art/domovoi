package com.domovoi.app.away

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock

/** Where the away link stands, for the chat's header and its one line. */
sealed interface AwayLink {
    /** Nothing running. */
    data object Idle : AwayLink

    /** Tor starting, or the handshake on its way: "Connecting to your house…"
     *  ([starting]: the house said its away link is still coming up, so
     *  "Your house is getting ready…" instead). */
    data class Connecting(val starting: Boolean = false) : AwayLink {
        val line: String get() = if (starting) AwayText.STARTING else AwayText.CONNECTING
    }

    data object Connected : AwayLink

    /** It didn't work: [line] says so in plain words. */
    data class Failed(val line: String) : AwayLink
}

/**
 * Away chat's one connection to the house, for the chat screen
 * (AWAY-CHAT-WIRE §2). The screen [acquire]s it while it is open and the
 * phone is off the home network; the transport (Tor) starts with the first
 * request, and stops [graceMs] after the last [release] (the chat closed,
 * or the app left the screen), so it never runs in the background.
 *
 * [onSilence]: the house closed without a word, or said `revoked` /
 * `away_off`; the app re-checks `GET /api/away/status` the next time it is
 * home (§8 item 8), and keeps the line meanwhile.
 */
class AwaySession(
    private val transport: AwayTransport,
    private val enrolment: () -> AwayEnrolment?,
    private val version: String,
    private val scope: CoroutineScope,
    private val onSilence: (byeCode: String?) -> Unit = {},
    /** A connection worked: the house's away link is up (its enrolment's
     *  state is `ready` from now on). */
    private val onReady: () -> Unit = {},
    private val graceMs: Long = STOP_AFTER_MS,
    private val opener: suspend (AwayStream, AwayEnrolment) -> AwayConnection = { stream, e ->
        AwayConnection.open(stream, e.noisePrivateBytes(), e.housePublicBytes() ?: throw AwaySilence("no house key"), version)
    },
) {
    private val _link = MutableStateFlow<AwayLink>(AwayLink.Idle)
    val link: StateFlow<AwayLink> = _link

    private val lock = Mutex()
    @Volatile private var current: AwayConnection? = null
    private var users = 0
    private var stopJob: Job? = null

    /** A transport stop on its way (off the main thread): the next
     *  connection waits for it, so an old stop never ends a new Tor. */
    @Volatile private var stopping: Job? = null

    val client = AwayClient { connection() }

    private val _aiOff = MutableStateFlow(false)

    /** The house said its AI is off (an `ai_off` refusal, or a reply marked
     *  as the first with AI off): away chat shows the notice and no attach.
     *  The away requests carry no `ai_off` field, so this is what was heard
     *  on this link; it starts over when the link stops. */
    val aiOff: StateFlow<Boolean> = _aiOff

    fun noteAiOff(off: Boolean) {
        _aiOff.value = off
    }

    init {
        AwayLinks.register(this)
    }

    /** Pictures this phone sent away, by the user message's id, in memory
     *  only: the house's copies aren't downloadable away (v1), so these are
     *  the ones the chat can still show. */
    private val held = java.util.concurrent.ConcurrentHashMap<Long, ByteArray>()

    fun holdPicture(messageId: Long, jpeg: ByteArray) {
        if (held.size >= HELD_PICTURES) held.clear()
        held[messageId] = jpeg
    }

    fun heldPicture(messageId: Long): ByteArray? = held[messageId]

    /** The household side ended (a switch, an unpair, room mode). */
    fun forgetHeld() = held.clear()

    /** The screen is using away chat: the transport may run. */
    @Synchronized
    fun acquire() {
        users++
        stopJob?.cancel()
        stopJob = null
    }

    /** The screen let go: everything stops [graceMs] later unless it is
     *  acquired again by then. */
    @Synchronized
    fun release() {
        users = (users - 1).coerceAtLeast(0)
        if (users == 0) {
            stopJob?.cancel()
            stopJob = scope.launch {
                delay(graceMs)
                stopNow(unlessInUse = true)
            }
        }
    }

    val inUse: Boolean @Synchronized get() = users > 0

    /** Close the connection and stop the transport (a server switch, an
     *  unpair, room mode, or shortly after the chat closed). Returns at once:
     *  the closing and Tor's stop (which can take seconds) run on
     *  Dispatchers.IO, and the next [connection] waits for them. */
    fun stopNow(): Job = stopNow(unlessInUse = false)

    /**
     * [unlessInUse]: the grace period's stop. It can wait a while for a Tor
     * start still in progress (ArtiTransport runs them one at a time); if
     * the chat came back meanwhile, Tor is wanted again, so it stays (B3:
     * an old stop must never end the Tor a new visit is using).
     */
    private fun stopNow(unlessInUse: Boolean): Job {
        val conn: AwayConnection?
        synchronized(this) {
            stopJob?.cancel()
            stopJob = null
            conn = current
            current = null
        }
        _link.value = AwayLink.Idle
        _aiOff.value = false
        val previous = stopping
        val job = scope.launch(Dispatchers.IO + NonCancellable) {
            previous?.join()
            runCatching { conn?.close() }
            runCatching { if (unlessInUse) transport.stopIf { !inUse } else transport.stop() }
        }
        stopping = job
        return job
    }

    /** The open connection, or a new one (Tor first, if it isn't running).
     *  Throws [AwayDropped] (with the line set) when the house can't be
     *  reached or refuses this phone. */
    suspend fun connection(): AwayConnection = lock.withLock {
        current?.takeIf { it.isOpen }?.let { return it }
        if (!inUse) throw AwayDropped(null)
        val e = enrolment() ?: run {
            _link.value = AwayLink.Failed(AwayText.NOT_SET_UP)
            throw AwayDropped("revoked")
        }
        val starting = AwayText.starting(e.state)
        _link.value = AwayLink.Connecting(starting)
        stopping?.join()
        val conn = try {
            val stream = transport.open(e)
            opener(stream, e)
        } catch (x: AwaySilence) {
            // Still coming up (its onion may not be out yet): not a house
            // that refused this phone, so no re-check; keep saying so.
            if (!starting) onSilence(null)
            _link.value = AwayLink.Failed(unreachable(starting))
            throw AwayDropped(null)
        } catch (x: OnionRefused) {
            // F4/F5: the descriptor needs a client-auth key this phone
            // doesn't hold (any more). Like silence: re-check at home.
            if (!starting && (x.socksCode == 0xF4 || x.socksCode == 0xF5)) onSilence(null)
            _link.value = AwayLink.Failed(unreachable(starting))
            throw AwayDropped(null)
        } catch (x: TorStopped) {
            // Our own stop (or a newer start) won: quiet, no "can't reach".
            _link.value = AwayLink.Idle
            throw AwayDropped(null)
        } catch (x: java.io.IOException) {
            _link.value = AwayLink.Failed(unreachable(starting))
            throw AwayDropped(null)
        } catch (x: kotlinx.coroutines.CancellationException) {
            if (_link.value is AwayLink.Connecting) _link.value = AwayLink.Idle
            throw x
        } catch (x: Throwable) {
            // Anything else from the transport (a native library that won't
            // load, say) is a house that can't be reached, never a crash.
            _link.value = AwayLink.Failed(unreachable(starting))
            throw AwayDropped(null)
        }
        current = conn
        _link.value = AwayLink.Connected
        if (starting) runCatching { onReady() }
        scope.launch {
            val c = conn.closed.first { it != null } ?: return@launch
            if (current === conn) current = null
            when (c.code) {
                "revoked", "away_off" -> {
                    onSilence(c.code)
                    _link.value = AwayLink.Failed(AwayText.forBye(c.code))
                }
                // A close that wasn't asked for: the next request
                // reconnects; nothing to say until then.
                else -> if (_link.value == AwayLink.Connected) _link.value = AwayLink.Idle
            }
        }
        conn
    }

    private fun unreachable(starting: Boolean) = if (starting) AwayText.STARTING else AwayText.UNREACHABLE

    companion object {
        /** "Shortly after the chat closes" (core-0070). */
        const val STOP_AFTER_MS = 20_000L
        private const val HELD_PICTURES = 24
    }
}
