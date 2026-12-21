package home.nuvio.onetube

import org.junit.jupiter.api.Test
import java.util.UUID
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertNotEquals
import kotlin.test.assertNotNull
import kotlin.test.assertTrue

class AccountHistoryTrackerTest {
    private val owner = AccountOwnerKey(UUID.randomUUID(), 1, UUID.randomUUID())
    private val other = AccountOwnerKey(UUID.randomUUID(), 1, UUID.randomUUID())
    private val video = "11111111111"
    private val media = "f".repeat(32)
    private var duration = 158_400_000L // 44 hours
    private var wall = 1_000_000L
    private var monotonic = 50_000L
    private var proofOwner = owner
    private var proofVideo = video
    private var proofActive = true
    private var proofTtl = 100_000L
    private var proofClockSkew = 0L
    private val verifier = HistoryMediaVerifier { _, sessionId, _ ->
        HistoryMediaProof(proofOwner, sessionId, proofVideo, duration, wall + proofTtl, wall + proofClockSkew, proofActive, false)
    }
    private val tracker = AccountHistoryTracker(owner, verifier, { wall }, { monotonic })
    private val operations = FixtureOperations()

    @Test fun reportsOnlyObservedIntervalsAndNoLongSeekOrPauseGaps() {
        val start = open(1000)
        assertEquals("ready", start.status)
        val oldHandle = assertNotNull(start.handle)
        assertTrue(operations.begins.isEmpty())
        assertEquals(1L, start.nextSequence)
        val rebound = open(1000)
        val handle = assertNotNull(rebound.handle)
        assertNotEquals(oldHandle, handle)
        assertEquals(1L, rebound.nextSequence)
        assertEquals(404, assertFailsWith<EngineException> { tracker.stop(jsonObject("handle" to oldHandle)) }.status)
        assertNotEquals(operations.prepared[0].nonce, operations.prepared[1].nonce)
        tick(5000)
        assertEquals("accepted", update(handle, 1, 6000).status)
        assertEquals(listOf(1000L), operations.begins.map { it.second })
        assertEquals(listOf(1000L to 6000L), operations.ranges)
        tick(5000)
        // An enormous forward seek on a 44h video, even without a seeking
        // sample, is not mistaken for watched time.
        assertEquals("ignored", update(handle, 2, 150_000_000).status)
        tick(5000)
        assertEquals("accepted", update(handle, 3, 150_005_000).status)
        tick(1000)
        assertEquals("ignored", update(handle, 4, 100_000_000, "seeking").status)
        tick(5000)
        assertEquals("ignored", update(handle, 5, 100_005_000, "buffering").status)
        tick(5000)
        assertEquals("ignored", update(handle, 6, 100_005_000).status)
        tick(5000)
        assertEquals("accepted", update(handle, 7, 100_010_000, "paused").status)
        tick(5000)
        assertEquals("ignored", update(handle, 8, 100_010_000).status)
        tick(5000)
        // A real final interval is reported exactly, without crediting the
        // remaining unwatched tail or setting a synthetic final flag.
        val final = update(handle, 9, 100_015_000, "ended")
        assertEquals("closed", final.status)
        assertTrue(final.accepted)
        assertEquals(listOf(1000L to 6000L, 150_000_000L to 150_005_000L,
            100_005_000L to 100_010_000L, 100_010_000L to 100_015_000L), operations.ranges)
        assertEquals(1, operations.begins.size)
    }

    @Test fun reporterRebindAfterProgressUsesFreshSequenceAndBoundedStartAttempts() {
        val first = assertNotNull(open(1000).handle)
        tick(5000)
        assertEquals("accepted", update(first, 1, 6000).status)
        val replacement = open(6000)
        val next = assertNotNull(replacement.handle)
        assertNotEquals(first, next)
        assertEquals(1L, replacement.nextSequence)
        assertEquals(404, assertFailsWith<EngineException> { tracker.stop(jsonObject("handle" to first)) }.status)
        tick(5000)
        assertEquals("accepted", update(next, 1, 11_000).status)
        assertEquals(listOf(1000L to 6000L, 6000L to 11_000L), operations.ranges)
        assertNotEquals(operations.begins[0].first, operations.begins[1].first)
        // A video-specific metadata failure does not poison later valid starts.
        operations.prepareUnavailable = true
        assertEquals("unavailable", open(11_000).status)
        operations.prepareUnavailable = false
        assertNotNull(open(11_000).handle)
        repeat(4) { assertNotNull(open(11_000).handle) }
        assertEquals(429, assertFailsWith<EngineException> { open(11_000) }.status)
        tick(60_000)
        assertNotNull(open(11_000).handle)
    }

    @Test fun durationRoundingToleranceClampsToShortestVerifiedDuration() {
        duration = 62_000L
        operations.metadataDuration = 59_500L // 2500ms shorter than trusted media
        val handle = assertNotNull(open(58_000, browserDuration = 60_000).handle)
        tick(2000)
        assertEquals("accepted", update(handle, 1, 60_000).status)
        assertEquals(listOf(58_000L to 59_500L), operations.ranges)
        assertEquals("history_media_unverified", assertFailsWith<EngineException> {
            open(58_000, browserDuration = 59_000) // proof differs by 3000ms
        }.reason)
    }

    @Test fun trustedMediaProofAllowsSmallNodeClockSkewButNotStaleOrExpiredEvidence() {
        proofClockSkew = 5000L
        assertNotNull(open(0).handle)
        proofClockSkew = 5001L
        assertEquals("history_media_unverified", assertFailsWith<EngineException> { open(0) }.reason)
        proofClockSkew = -120_001L
        assertEquals("history_media_unverified", assertFailsWith<EngineException> { open(0) }.reason)
        proofClockSkew = 1000L
        proofTtl = 0L
        assertEquals("history_media_unverified", assertFailsWith<EngineException> { open(0) }.reason)
    }

    @Test fun proofAndConsentAndPausedPolicyFailClosed() {
        proofOwner = other
        assertEquals("history_media_unverified", assertFailsWith<EngineException> { open(0) }.reason)
        proofOwner = owner
        proofVideo = "22222222222"
        assertFailsWith<EngineException> { open(0) }
        proofVideo = video
        assertEquals("history_consent_required", assertFailsWith<EngineException> { open(0, false) }.reason)
        operations.policy = HistoryPermission.UNKNOWN
        assertEquals("unavailable", open(0).status)
        operations.policy = HistoryPermission.PAUSED
        assertEquals("paused", open(0).status)
        assertTrue(operations.prepared.isEmpty())
        operations.policy = HistoryPermission.ALLOWED
        val handle = assertNotNull(open(0).handle)
        operations.policy = HistoryPermission.PAUSED
        tick(5000)
        assertEquals("history_paused", update(handle, 1, 5000).reason)
        assertTrue(operations.ranges.isEmpty())
        operations.policy = HistoryPermission.ALLOWED
        val second = assertNotNull(open(5000).handle)
        tick(5000)
        assertEquals("history_consent_revoked", update(second, 1, 10_000, consent = false).reason)
        assertTrue(operations.ranges.isEmpty())
        val third = assertNotNull(open(5000).handle)
        proofActive = false
        tick(5000)
        // A fresh proof is mandatory for a new lease, but an existing
        // valid lease permits browser-buffered playback without new downloads.
        assertEquals("accepted", update(third, 1, 10_000).status)
        tracker.stop(jsonObject("handle" to third))
        assertEquals("history_media_unverified", assertFailsWith<EngineException> { open(10_000) }.reason)
    }

    @Test fun delayedMetadataAndBufferedLongSessionUseInitialReceiptAndMediaExpiry() {
        proofTtl = 7_200_000L
        operations.prepareDelay = 4000
        val start = open(0)
        val handle = assertNotNull(start.handle)
        tick(1000)
        assertEquals("accepted", update(handle, 1, 5000).status)
        proofActive = false // no recent delivery after buffer fill
        var sequence = 2L
        // Maintain the authenticated session beyond the previous 90m cap
        // without fabricating elapsed playback while paused.
        repeat(92) {
            tick(60_000)
            assertEquals("ignored", update(handle, sequence++, 5000, "paused").status)
        }
        tick(1000)
        assertEquals("ignored", update(handle, sequence++, 5000).status)
        tick(5000)
        assertEquals("accepted", update(handle, sequence, 10_000).status)
        assertEquals(listOf(0L to 5000L, 5000L to 10_000L), operations.ranges)
        assertEquals(7_200_000L + 1_000_000L, start.expiresAt)
    }

    @Test fun expiryDuringSlowPermissionOrPlaybackRecordDoesNotSendWatchtime() {
        proofTtl = 6000
        val handle = assertNotNull(open(0).handle)
        tick(1000)
        operations.permissionDelay = 6000
        assertEquals("history_session_expired", update(handle, 1, 1000).reason)
        assertTrue(operations.begins.isEmpty())
        assertTrue(operations.ranges.isEmpty())
        operations.permissionDelay = 0
        val next = assertNotNull(open(0).handle)
        tick(1000)
        operations.beginDelay = 6000
        assertEquals("history_session_expired", update(next, 1, 1000).reason)
        assertEquals(1, operations.begins.size)
        assertTrue(operations.ranges.isEmpty())
    }

    @Test fun sequentialBoundedSamplesDoNotReplayOrTrustCrossOwnerHandle() {
        val handle = assertNotNull(open(0).handle)
        val foreign = AccountHistoryTracker(other, verifier, { wall }, { monotonic })
        assertEquals(404, assertFailsWith<EngineException> {
            foreign.update(sample(handle, 1, 5000), operations)
        }.status)
        tick(100)
        assertEquals("ignored", update(handle, 1, 5000).status)
        tick(5000)
        assertEquals("accepted", update(handle, 2, 10_500).status)
        // Clip small timing jitter to the server's elapsed time, never credit
        // the client's extra 500ms.
        assertEquals(listOf(5000L to 10_000L), operations.ranges)
        assertEquals(409, assertFailsWith<EngineException> { update(handle, 2, 10_500) }.status)
        operations.failWrite = true
        tick(5000)
        assertEquals("history_update_unverified", update(handle, 3, 15_500).reason)
        assertEquals(404, assertFailsWith<EngineException> { update(handle, 3, 15_500) }.status)
        operations.failWrite = false
        val next = assertNotNull(open(15_500).handle)
        assertNotEquals(handle, next)
        assertNotEquals(operations.prepared[0].nonce, operations.prepared[1].nonce)
        tracker.stop(jsonObject("handle" to next))
        assertEquals(1, operations.begins.size)
    }

    private fun open(position: Long, consent: Boolean = true, browserDuration: Long = duration) = tracker.start(jsonObject(
        "videoId" to video, "mediaSessionId" to media, "durationMs" to browserDuration, "positionMs" to position,
        "rate" to 1.0, "consent" to consent), operations)
    private fun update(handle: String, seq: Long, position: Long, state: String = "playing", consent: Boolean = true) =
        tracker.update(sample(handle, seq, position, state, consent), operations)
    private fun sample(handle: String, seq: Long, position: Long, state: String = "playing", consent: Boolean = true) =
        jsonObject("handle" to handle, "sequence" to seq, "positionMs" to position, "rate" to 1.0, "state" to state, "consent" to consent)
    private fun tick(delta: Long) { wall += delta; monotonic += delta }

    private inner class FixtureOperations : HistoryOperations {
        var policy = HistoryPermission.ALLOWED
        val prepared = mutableListOf<HistoryTrackingContext>()
        val begins = mutableListOf<Pair<String, Long>>()
        val ranges = mutableListOf<Pair<Long, Long>>()
        var failWrite = false
        var prepareDelay = 0L
        var permissionDelay = 0L
        var beginDelay = 0L
        var metadataDuration: Long? = null
        var prepareUnavailable = false
        override fun permission(): HistoryPermission { tick(permissionDelay); return policy }
        override fun prepare(videoId: String, nonce: String): HistoryTrackingContext? {
            tick(prepareDelay)
            if (prepareUnavailable) return null
            return HistoryTrackingContext(videoId, nonce, metadataDuration ?: duration, "event", "visitor", "of").also(prepared::add)
        }
        override fun begin(context: HistoryTrackingContext, startMs: Long) {
            begins += context.nonce to startMs
            tick(beginDelay)
        }
        override fun report(context: HistoryTrackingContext, startMs: Long, endMs: Long) {
            if (failWrite) throw EngineException(503, "fixture_ambiguous_write")
            ranges += startMs to endMs
        }
    }
}
