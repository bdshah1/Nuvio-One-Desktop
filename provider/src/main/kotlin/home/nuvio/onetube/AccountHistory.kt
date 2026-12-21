package home.nuvio.onetube

import com.google.gson.JsonObject
import java.security.SecureRandom
import java.util.Base64
import java.util.UUID
import kotlin.math.abs

internal const val MAX_HISTORY_DURATION_MS = 604_800_000L
private const val MAX_MEDIA_SESSION_LEASE_MS = 7_200_000L // existing media service TTL
private const val DURATION_TOLERANCE_MS = 2500L
private const val MAX_STARTS_PER_MINUTE = 8

/** Only a trusted media service may attest to this state. Never synthesize it from a browser body. */
internal data class HistoryMediaProof(
    val owner: AccountOwnerKey,
    val mediaSessionId: String,
    val videoId: String,
    val durationMs: Long,
    val expiresAt: Long,
    val lastMediaDeliveryAt: Long,
    val active: Boolean,
    val live: Boolean,
)

internal fun interface HistoryMediaVerifier {
    fun verify(owner: AccountOwnerKey, mediaSessionId: String, videoId: String): HistoryMediaProof?
}

internal enum class HistoryPermission { ALLOWED, PAUSED, UNKNOWN }

/** Account-bound player metadata. None of these values are exposed to the browser. */
internal data class HistoryTrackingContext(
    val videoId: String,
    val nonce: String,
    val durationMs: Long,
    val eventId: String,
    val visitorMonitoring: String,
    val ofParam: String,
    val identityId: String? = null,
    val channelPageId: String? = null,
    val visitorData: String? = null,
) {
    override fun toString() = "HistoryTrackingContext(redacted)"
}

/** Testable tracking handshake. Production implementations must qualify paused-history behavior. */
internal interface HistoryOperations {
    fun permission(): HistoryPermission
    fun prepare(videoId: String, nonce: String): HistoryTrackingContext?
    fun begin(context: HistoryTrackingContext, startMs: Long)
    fun report(context: HistoryTrackingContext, startMs: Long, endMs: Long)
}

internal data class HistoryStartResult(val status: String, val handle: String? = null,
                                       val expiresAt: Long? = null, val nextSequence: Long? = null)
internal data class HistoryUpdateResult(val status: String, val nextSequence: Long? = null,
                                        val reason: String? = null, val accepted: Boolean = false)

/**
 * A grant owns its tracker. All requests arrive under the verified profile's existing
 * serialized account lock. A restart/disconnect discards playback sessions, never
 * replays old Nuvio progress, and never shares a playback nonce or metadata.
 */
internal class AccountHistoryTracker(
    private val owner: AccountOwnerKey,
    private val verifier: HistoryMediaVerifier,
    private val wall: () -> Long = System::currentTimeMillis,
    private val monotonic: () -> Long = { System.nanoTime() / 1_000_000L },
) {
    private data class Session(
        val handle: String,
        val mediaSessionId: String,
        val context: HistoryTrackingContext,
        val durationMs: Long,
        val browserDurationMs: Long,
        val expiresAt: Long,
        var receiptMs: Long,
        var positionMs: Long,
        var rate: Double,
        var state: String,
        var nextSequence: Long = 1,
        var begun: Boolean = false,
    )

    private val random = SecureRandom()
    private val sessions = linkedMapOf<String, Session>()
    private val startReceipts = ArrayDeque<Long>()
    private var deniedReason: String? = null

    fun start(args: JsonObject, operations: HistoryOperations): HistoryStartResult {
        prune()
        val startReceipt = monotonic()
        val startWall = wall()
        if (!consent(args)) throw EngineException(403, "history_consent_required")
        deniedReason?.let { return HistoryStartResult(if (it == "history_paused") "paused" else "unavailable") }
        val video = args.requiredText("videoId", 11).takeIf { it.matches(Regex("[A-Za-z0-9_-]{11}")) }
            ?: invalid()
        val media = args.requiredText("mediaSessionId", 32).takeIf { it.matches(Regex("[a-f0-9]{32}")) }
            ?: invalid()
        val duration = integral(args, "durationMs").takeIf { it in 1..MAX_HISTORY_DURATION_MS } ?: invalid()
        val position = integral(args, "positionMs").takeIf { it in 0..duration } ?: invalid()
        val rate = rate(args)
        while (startReceipts.firstOrNull()?.let { startReceipt - it >= 60_000L } == true) startReceipts.removeFirst()
        if (startReceipts.size >= MAX_STARTS_PER_MINUTE) throw EngineException(429, "history_session_busy")
        startReceipts.addLast(startReceipt)
        val proof = verifiedMedia(media, video, duration) ?: throw EngineException(403, "history_media_unverified")
        // The caller first observes actual HTML media advancement. The server
        // establishes its own baseline now, without crediting any prior watch.
        when (operations.permission()) {
            HistoryPermission.PAUSED -> { sessions.clear(); return HistoryStartResult("paused") }
            HistoryPermission.UNKNOWN -> return HistoryStartResult("unavailable")
            HistoryPermission.ALLOWED -> Unit
        }
        sessions.values.firstOrNull { it.mediaSessionId == media }?.let {
            if (it.context.videoId != video) throw EngineException(409, "history_session_conflict")
            // A replacement reporter cannot reuse the old reporter's sequence,
            // nonce or observed-time baseline. Close just that prior handle;
            // a delayed stop from it cannot affect the new playback.
            sessions.remove(it.handle)
        }
        if (sessions.size >= 4) throw EngineException(429, "history_session_busy")
        val nonce = Base64.getUrlEncoder().withoutPadding().encodeToString(ByteArray(12).also(random::nextBytes))
        val prepared = try { operations.prepare(video, nonce) }
        catch (e: EngineException) {
            if (e.reason in setOf("history_paused", "history_google_denied")) {
                deniedReason = e.reason
                sessions.clear()
                return HistoryStartResult(if (e.reason == "history_paused") "paused" else "unavailable")
            }
            throw e
        }
        val context = prepared?.takeIf {
            it.videoId == video && it.nonce == nonce && abs(it.durationMs - proof.durationMs) <= DURATION_TOLERANCE_MS &&
                printableToken(it.eventId, 4096) && printableToken(it.visitorMonitoring, 4096) && printableToken(it.ofParam, 4096)
        } ?: return HistoryStartResult("unavailable")
        val expiresAt = minOf(proof.expiresAt, startWall + MAX_MEDIA_SESSION_LEASE_MS)
        if (expiresAt <= wall()) return HistoryStartResult("unavailable")
        val watchedDuration = minOf(duration, proof.durationMs, context.durationMs)
        val session = Session(UUID.randomUUID().toString(), media, context, watchedDuration, duration,
            expiresAt, startReceipt, minOf(position, watchedDuration), rate, "playing")
        sessions[session.handle] = session
        return HistoryStartResult("ready", session.handle, expiresAt, session.nextSequence)
    }

    fun update(args: JsonObject, operations: HistoryOperations): HistoryUpdateResult {
        prune()
        val handle = args.requiredText("handle", 40)
        val session = sessions[handle] ?: throw EngineException(404, "history_session_not_found")
        if (!consent(args)) return close(session, "history_consent_revoked")
        val sequence = integral(args, "sequence")
        if (sequence != session.nextSequence || sequence !in 1..100_000L)
            throw EngineException(409, "history_sequence_mismatch")
        val position = integral(args, "positionMs").takeIf { it in 0..session.browserDurationMs + DURATION_TOLERANCE_MS }
            ?.coerceAtMost(session.durationMs) ?: invalid()
        val rate = rate(args)
        val state = args.requiredText("state", 12).takeIf {
            it in setOf("playing", "paused", "seeking", "buffering", "ended")
        } ?: invalid()
        val receipt = monotonic()
        val elapsed = receipt - session.receiptMs
        val delta = position - session.positionMs
        val maximum = (elapsed.coerceAtLeast(0) * session.rate).toLong()
        val start = session.positionMs
        val end = minOf(position, start + maximum)
        val eligible = session.state == "playing" && state in setOf("playing", "paused", "ended") &&
            rate == session.rate && elapsed in 1000..20_000L && delta > 0 && delta <= maximum + 750L && end - start >= 500L
        // Consume the sample before any external operation. Lost or failed
        // mutation responses can never trigger a duplicate watchtime report.
        session.nextSequence++
        session.receiptMs = receipt
        session.positionMs = position
        session.rate = rate
        session.state = state
        if (!eligible) return if (state == "ended") close(session, null)
            else HistoryUpdateResult("ignored", session.nextSequence)

        // Fresh delivery is required on the initial lease only. A browser can
        // legitimately sustain playback from an already-buffered rendition.
        // The grant generation, consent, session expiry and server-observed
        // intervals still control every update; source replacement stops it.
        val permission = try { operations.permission() }
        catch (_: EngineException) { return close(session, "history_permission_unverified") }
        when (permission) {
            HistoryPermission.PAUSED -> {
                sessions.clear()
                return HistoryUpdateResult("closed", session.nextSequence, "history_paused")
            }
            HistoryPermission.UNKNOWN -> return close(session, "history_permission_unverified")
            HistoryPermission.ALLOWED -> Unit
        }
        if (wall() >= session.expiresAt) return close(session, "history_session_expired")
        try {
            if (!session.begun) {
                operations.begin(session.context, start)
                session.begun = true
            }
            if (wall() >= session.expiresAt) return close(session, "history_session_expired")
            // Exact observed forward interval only. No near-end/full-watch
            // shortcut and no credit for seek, buffer or sponsor-skipped media.
            operations.report(session.context, start, end)
        } catch (e: EngineException) {
            // A tracking write can have committed despite an ambiguous HTTP
            // response. Close rather than replay or fabricate a successful credit.
            if (e.reason in setOf("history_paused", "history_google_denied")) {
                deniedReason = e.reason
                sessions.clear()
                return HistoryUpdateResult("closed", session.nextSequence, e.reason)
            }
            return close(session, "history_update_unverified")
        }
        return if (state == "ended") close(session, null, accepted = true) else HistoryUpdateResult("accepted", session.nextSequence)
    }

    fun stop(args: JsonObject): HistoryUpdateResult {
        prune()
        val handle = args.requiredText("handle", 40)
        val session = sessions[handle] ?: throw EngineException(404, "history_session_not_found")
        return close(session, null)
    }

    private fun verifiedMedia(media: String, video: String, duration: Long): HistoryMediaProof? {
        val proof = verifier.verify(owner, media, video) ?: return null
        val now = wall()
        return proof.takeIf {
            it.owner == owner && it.mediaSessionId == media && it.videoId == video && it.active && !it.live &&
                it.durationMs in 1..MAX_HISTORY_DURATION_MS && abs(it.durationMs - duration) <= DURATION_TOLERANCE_MS &&
                // The authenticated proof can come from another Swarm node.
                // A small upper skew tolerance does not extend the stale window
                // or the strict media-session expiration.
                it.expiresAt > now && it.lastMediaDeliveryAt in (now - 120_000L)..(now + 5000L)
        }
    }

    private fun prune() {
        val now = wall()
        val receipt = monotonic()
        sessions.entries.removeIf { (_, value) -> value.expiresAt <= now || receipt - value.receiptMs > 90_000L }
    }

    private fun close(session: Session, reason: String?, accepted: Boolean = false): HistoryUpdateResult {
        sessions.remove(session.handle)
        return HistoryUpdateResult("closed", session.nextSequence, reason, accepted)
    }

    private fun consent(args: JsonObject) = args.get("consent")?.takeIf {
        it.isJsonPrimitive && it.asJsonPrimitive.isBoolean
    }?.asBoolean == true

    private fun integral(args: JsonObject, name: String): Long = args.get(name)?.takeIf {
        it.isJsonPrimitive && it.asJsonPrimitive.isNumber
    }?.asString?.toLongOrNull() ?: invalid()

    private fun rate(args: JsonObject): Double = args.get("rate")?.takeIf {
        it.isJsonPrimitive && it.asJsonPrimitive.isNumber
    }?.asDouble?.takeIf { it.isFinite() && it in 0.25..4.0 } ?: invalid()

    private fun invalid(): Nothing = throw EngineException(400, "invalid_history_sample")
}
