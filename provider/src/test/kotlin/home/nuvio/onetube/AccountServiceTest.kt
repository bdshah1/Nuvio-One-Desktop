package home.nuvio.onetube

import com.google.gson.JsonObject
import com.google.gson.JsonParser
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.AfterEach
import org.junit.jupiter.api.io.TempDir
import java.nio.file.Path
import java.util.UUID
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertNotEquals
import kotlin.test.assertNull
import kotlin.test.assertTrue

/** Synthetic TV responses only. Never contacts Google or the home account service. */
class AccountServiceTest {
    private var now = 1_000_000L
    private val owner = AccountOwner(AccountOwnerKey(UUID.randomUUID(), 1, UUID.randomUUID()), null, 0)
    private val other = AccountOwner(AccountOwnerKey(UUID.randomUUID(), 1, UUID.randomUUID()), null, 0)
    private val identity = AccountIdentity("yt-primary:subject_123456789012345678901", "Primary", null, null)
    private val brand = AccountIdentity("yt-page:987654321", "Brand", null, "987654321")
    private val issuedConfiguration = DeviceConfig("fixture.apps.googleusercontent.com", "dummy-client-secret")
    private val transport = FixtureTransport()
    private val service = AccountService(transport) { now }
    private val openedStores = mutableListOf<EncryptedAccountStore>()

    @AfterEach fun closeStores() { openedStores.forEach { it.close() } }
    private fun openStore(dir: Path, key: ByteArray) = EncryptedAccountStore(dir, key).also(openedStores::add)

    @Test fun disabledServicePreservesGuestAndRejectsAuthorization() {
        val disabled = AccountService(null) { now }
        val status = disabled.dispatch(owner, "status", JsonObject()) as AccountStatus
        assertEquals("disabled", status.status)
        assertFalse(status.capabilities.browse)
        assertFalse(status.capabilities.write)
        assertEquals(503, assertFailsWith<EngineException> { disabled.dispatch(owner, "begin", JsonObject()) }.status)
    }

    @Test fun activationPollingPacingAndAccountSelection() {
        transport.polls.addAll(listOf("slow_down", "pending", "authorized"))
        val state = begin()
        assertEquals("pending", state.status)
        assertEquals(5000L, state.pollIntervalMs)
        assertEquals(state.handle, begin().handle)
        assertEquals(0, transport.pollCalls)
        assertEquals("pending", poll(owner, state.handle).status)
        assertEquals(0, transport.pollCalls)
        now += 5000
        assertEquals(10000L, poll(owner, state.handle).pollIntervalMs)
        now += 9999
        assertEquals("pending", poll(owner, state.handle).status)
        assertEquals(1, transport.pollCalls)
        now += 1
        assertEquals("pending", poll(owner, state.handle).status)
        now += 10000
        val authorized = poll(owner, state.handle)
        assertEquals("select", authorized.status)
        assertEquals(listOf(identity, brand), authorized.identities)
        assertEquals(404, assertFailsWith<EngineException> { poll(other, state.handle) }.status)
        assertEquals(400, assertFailsWith<EngineException> { select(owner, state.handle, "bad") }.status)
        val connected = select(owner, state.handle, brand.id) as AccountStatus
        assertEquals(brand, connected.identity)
        assertEquals("connected", connected.status)
        assertEquals("disconnected", status(other).status)
        assertFalse(connected.capabilities.write)
    }

    @Test fun ownerScopedBrowseCursorAndProfileReplacement() {
        connect(owner, identity.id)
        val home = service.dispatch(owner, "home", JsonObject()) as Page
        assertEquals(listOf("First shelf", "Second shelf"), home.rows.map { it.title })
        assertEquals(listOf("11111111111", "22222222222"), home.items.map { it.videoId })
        val cursor = assertNotNull(home.continuation)
        assertFalse(cursor.contains("upstream"))
        connect(other, brand.id)
        assertEquals(404, assertFailsWith<EngineException> {
            service.dispatch(other, "more", jsonObject("continuation" to cursor))
        }.status)
        val next = service.dispatch(owner, "more", jsonObject("continuation" to cursor)) as Page
        assertEquals("33333333333", next.items.single().videoId)
        assertEquals(404, assertFailsWith<EngineException> {
            service.dispatch(owner, "more", jsonObject("continuation" to cursor))
        }.status)
        val replacement = owner.copy(key = owner.key.copy(profile = UUID.randomUUID()))
        assertEquals("disconnected", status(replacement).status)
        assertEquals("disconnected", status(owner).status)
        assertEquals("connected", status(other).status)
    }

    @Test fun ownerLinkMismatchInvalidatesGrantAndPending() {
        connect(owner, identity.id)
        val mismatched = owner.copy(linkedId = brand.id, linkRevision = 2)
        assertEquals("disconnected", status(mismatched).status)
        assertEquals(401, assertFailsWith<EngineException> { service.dispatch(mismatched, "home", JsonObject()) }.status)
        val attempt = begin(mismatched)
        now += 5000
        assertEquals(listOf(brand), poll(mismatched, attempt.handle).identities)
        assertEquals(404, assertFailsWith<EngineException> { select(owner, attempt.handle, brand.id) }.status)
    }

    @Test fun expiryCancelAndDisconnectDiscardPendingTokens() {
        val expired = begin()
        now = assertNotNull(expired.expiresAt)
        assertEquals("expired", poll(owner, expired.handle).status)
        val cancelled = begin()
        service.dispatch(owner, "cancel", jsonObject("handle" to cancelled.handle))
        assertEquals(404, assertFailsWith<EngineException> { poll(owner, cancelled.handle) }.status)
        connect(owner, brand.id)
        assertEquals("disconnected", (service.dispatch(owner, "disconnect", JsonObject()) as AccountStatus).status)
        assertEquals(401, assertFailsWith<EngineException> { service.dispatch(owner, "home", JsonObject()) }.status)
    }

    @Test fun refreshIsScopedAndRetainsRotatedGrant() {
        connect(owner, identity.id)
        now += 100_000
        val page = service.dispatch(owner, "history", JsonObject()) as Page
        assertEquals(listOf("44444444444", "55555555555"), page.items.map { it.videoId })
        assertEquals(1, transport.refreshCalls)
        assertEquals("refresh-1", transport.receivedRefresh)
        assertEquals(issuedConfiguration, transport.refreshConfiguration)
        assertEquals("access-2", transport.browseAccess)
        service.dispatch(owner, "history", JsonObject())
        assertEquals(1, transport.refreshCalls)
        now += 100_000
        service.dispatch(owner, "history", JsonObject())
        assertEquals("refresh-2", transport.receivedRefresh)
        assertEquals(2, transport.refreshCalls)
    }

    @Test fun access401RefreshesExactlyOnceAndInvalidClientDoesNotDiscardGrant(@TempDir dir: Path) {
        val store = openStore(dir, ByteArray(32))
        val current = AccountService(transport, store) { now }
        val attempt = current.dispatch(owner, "begin", JsonObject()) as ActivationState
        now += 5000
        current.dispatch(owner, "poll", jsonObject("handle" to attempt.handle))
        current.dispatch(owner, "select", jsonObject("handle" to attempt.handle, "identityId" to identity.id))
        var first = true
        transport.onBrowse = {
            if (first) { first = false; throw EngineException(401, "youtube_reauthorize") }
        }
        current.dispatch(owner, "history", JsonObject())
        assertEquals(1, transport.refreshCalls)
        assertEquals(issuedConfiguration, transport.refreshConfiguration)
        assertEquals("access-2", transport.browseAccess)
        transport.onBrowse = { throw EngineException(401, "youtube_reauthorize") }
        assertEquals(401, assertFailsWith<EngineException> { current.dispatch(owner, "history", JsonObject()) }.status)
        assertEquals(2, transport.refreshCalls)
        assertNotNull(store.load(owner.key))
        now += 100_000
        transport.refreshFailure = EngineException(503, "youtube_client_unavailable")
        assertEquals(503, assertFailsWith<EngineException> { current.dispatch(owner, "history", JsonObject()) }.status)
        assertNotNull(store.load(owner.key))
        transport.refreshFailure = EngineException(401, "youtube_grant_revoked")
        assertEquals("youtube_grant_revoked", assertFailsWith<EngineException> { current.dispatch(owner, "history", JsonObject()) }.reason)
        assertNull(store.load(owner.key))
    }

    @Test fun issuedGrantSurvivesUncertainLinkAndLinkedToUnlinkedFailsClosed(@TempDir dir: Path) {
        val store = openStore(dir, ByteArray(32))
        val current = AccountService(transport, store) { now }
        val attempt = current.dispatch(owner, "begin", JsonObject()) as ActivationState
        now += 5000
        current.dispatch(owner, "poll", jsonObject("handle" to attempt.handle))
        assertEquals("account_link_unverified", assertFailsWith<EngineException> {
            current.dispatch(owner, "select", jsonObject("handle" to attempt.handle, "identityId" to identity.id)) { _, _ ->
                assertNotNull(store.load(owner.key))
                assertFalse(store.load(owner.key)!!.linked)
                throw EngineException(503, "account_link_unverified")
            }
        }.reason)
        val linked = owner.copy(linkedId = identity.id, linkRevision = 123)
        assertEquals("connected", (current.dispatch(linked, "status", JsonObject()) as AccountStatus).status)
        assertTrue(store.load(owner.key)!!.linked)
        assertEquals("disconnected", (current.dispatch(linked.copy(linkedId = null), "status", JsonObject()) as AccountStatus).status)
        assertNull(store.load(owner.key))
    }

    @Test fun subscribedChannelsExposeStableIdsAndPagedSnapshot() {
        connect(owner, identity.id)
        transport.channelCount = 105
        val first = service.dispatch(owner, "channels", JsonObject()) as Page
        assertEquals(100, first.items.size)
        assertTrue(first.items.all { it.channelId?.startsWith("UC") == true && it.kind == "CHANNEL" })
        val handle = assertNotNull(first.continuation)
        connect(other, identity.id)
        assertEquals(404, assertFailsWith<EngineException> {
            service.dispatch(other, "more", jsonObject("continuation" to handle))
        }.status)
        val last = service.dispatch(owner, "more", jsonObject("continuation" to handle)) as Page
        assertEquals(5, last.items.size)
        assertNull(last.continuation)
        assertEquals(105, (first.items + last.items).distinctBy { it.channelId }.size)
    }

    @Test fun channelDirectorySnapshotsAreIndependentAndSingleUse() {
        connect(owner, identity.id)
        transport.channelCount = 205
        val first = service.dispatch(owner, "channels", JsonObject()) as Page
        val second = service.dispatch(owner, "channels", JsonObject()) as Page
        val firstHandle = assertNotNull(first.continuation)
        val secondHandle = assertNotNull(second.continuation)
        val firstNext = service.dispatch(owner, "more", jsonObject("continuation" to firstHandle)) as Page
        val secondNext = service.dispatch(owner, "more", jsonObject("continuation" to secondHandle)) as Page
        assertEquals(firstNext.items, secondNext.items)
        assertEquals(5, (service.dispatch(owner, "more", jsonObject("continuation" to assertNotNull(firstNext.continuation))) as Page).items.size)
        assertEquals(5, (service.dispatch(owner, "more", jsonObject("continuation" to assertNotNull(secondNext.continuation))) as Page).items.size)
        assertEquals(404, assertFailsWith<EngineException> {
            service.dispatch(owner, "more", jsonObject("continuation" to firstHandle))
        }.status)
    }

    @Test fun malformedOptionalProjectionDoesNotInvalidateLegacyPage() {
        assertNull(optionalSubscriptionSections { throw IllegalArgumentException("unsupported renderer") })
        assertNull(optionalSubscriptionSections { throw EngineException(502, "channel_list_too_large") })
    }

    @Test fun richSubscriptionsAreAdditiveAndClassifyOnlyExplicitShelves() {
        connect(owner, identity.id)
        transport.richSubscriptions = true
        val legacy = service.dispatch(owner, "subscriptions", JsonObject()) as Page
        assertNull(legacy.sections)
        val enhanced = service.dispatch(owner, "subscriptions", jsonObject("sections" to true)) as Page
        val rich = assertNotNull(enhanced.sections)
        assertTrue(enhanced.rows.isEmpty())
        assertEquals(listOf("11111111111", "22222222222"), rich.relevant.map { it.videoId })
        assertEquals(listOf("33333333333", "44444444444", "55555555555", "77777777777", "88888888888"), rich.latest.map { it.videoId })
        assertEquals(listOf("66666666666"), rich.shorts.map { it.videoId })
        assertTrue(rich.shorts.single().isShorts)
        assertEquals(legacy.items, enhanced.items)
        assertEquals(2, rich.directory.items.size)
        assertEquals(1, rich.topChannels.size)
    }

    @Test fun accountRelatedKeepsPrivateOrderedRowsAndScopedNextContinuations() {
        connect(owner, brand.id)
        val page = service.dispatch(owner, "related", jsonObject("videoId" to "11111111111", "grouped" to true)) as Page
        assertEquals("yt-page:987654321", transport.relatedIdentity)
        assertEquals(listOf("Recommended", "Suggestions"), page.rows.map { it.title })
        val handle = assertNotNull(page.rows.first().continuation)
        connect(other, identity.id)
        assertEquals(404, assertFailsWith<EngineException> {
            service.dispatch(other, "more", jsonObject("continuation" to handle))
        }.status)
        val next = service.dispatch(owner, "more", jsonObject("continuation" to handle)) as Page
        assertEquals("33333333333", next.items.single().videoId)
        assertEquals("yt-page:987654321", transport.relatedIdentity)
    }

    @Test fun historyCapabilityRequiresQualifiedTransportFlagVerifierAndSelectedGrant() {
        val mediaId = "a".repeat(32)
        val videoId = "11111111111"
        val verifyMedia = HistoryMediaVerifier { key, id, expectedVideo ->
            assertEquals(videoId, expectedVideo)
            HistoryMediaProof(key, id, videoId, 60_000, now + 60_000, now, true, false)
        }
        val disabled = AccountService(transport, historyEnabled = true, historyVerifier = verifyMedia) { now }
        assertFalse((disabled.dispatch(owner, "status", JsonObject()) as AccountStatus).capabilities.history)
        transport.historySupport = true
        val flagOff = AccountService(transport, historyVerifier = verifyMedia) { now }
        assertFalse((flagOff.dispatch(owner, "status", JsonObject()) as AccountStatus).capabilities.history)
        val noVerifier = AccountService(transport, historyEnabled = true) { now }
        assertFalse((noVerifier.dispatch(owner, "status", JsonObject()) as AccountStatus).capabilities.history)
        assertFalse(GoogleTVAccountTransport({ issuedConfiguration }).historyTrackingAvailable)
        val qualified = AccountService(transport, historyEnabled = true, historyVerifier = verifyMedia,
            historyMonotonic = { now }) { now }
        fun authorize(account: AccountOwner, id: String): String {
            val activation = qualified.dispatch(account, "begin", JsonObject()) as ActivationState
            now += 5000
            qualified.dispatch(account, "poll", jsonObject("handle" to activation.handle))
            val status = qualified.dispatch(account, "select", jsonObject("handle" to activation.handle, "identityId" to id)) as AccountStatus
            assertTrue(status.capabilities.history)
            assertFalse(status.historyConsent)
            return assertNotNull(status.historyBinding)
        }
        val binding = authorize(owner, brand.id)
        val startRequest = jsonObject("videoId" to videoId, "mediaSessionId" to mediaId,
            "positionMs" to 0, "durationMs" to 60_000, "rate" to 1.0, "consent" to true, "historyBinding" to binding)
        assertEquals("history_consent_required", assertFailsWith<EngineException> {
            qualified.dispatch(owner, "history-start", startRequest)
        }.reason)
        assertEquals(409, assertFailsWith<EngineException> {
            qualified.dispatch(owner, "history-consent", jsonObject("enabled" to true, "historyBinding" to "stale"))
        }.status)
        assertTrue((qualified.dispatch(owner, "history-consent", jsonObject("enabled" to true, "historyBinding" to binding)) as HistoryConsentResult).historyConsent)
        val start = qualified.dispatch(owner, "history-start", startRequest) as HistoryStartResult
        val handle = assertNotNull(start.handle)
        assertEquals(brand.id, transport.historyIdentity)
        val otherBinding = authorize(other, identity.id)
        qualified.dispatch(other, "history-consent", jsonObject("enabled" to true, "historyBinding" to otherBinding))
        val sample = jsonObject("handle" to handle, "sequence" to 1, "positionMs" to 5000, "rate" to 1.0,
            "state" to "playing", "consent" to true)
        assertEquals(404, assertFailsWith<EngineException> { qualified.dispatch(other, "history-update", sample) }.status)
        assertEquals("accepted", (qualified.dispatch(owner, "history-update", sample) as HistoryUpdateResult).status)
        assertEquals(brand.id, transport.historyIdentity)
        assertEquals(listOf(brand.id to (0L to 5000L)), transport.historyReports)
        assertTrue((qualified.dispatch(owner, "history", jsonObject("historyBinding" to binding)) as Page).items.isNotEmpty())
        assertEquals(409, assertFailsWith<EngineException> {
            qualified.dispatch(other, "history", jsonObject("historyBinding" to binding))
        }.status)
        val revoked = qualified.dispatch(owner, "history-consent", jsonObject("enabled" to false)) as HistoryConsentResult
        assertFalse(revoked.historyConsent)
        val newBinding = assertNotNull(revoked.historyBinding)
        assertNotEquals(binding, newBinding)
        assertEquals(409, assertFailsWith<EngineException> {
            qualified.dispatch(owner, "history", jsonObject("historyBinding" to binding))
        }.status)
        assertEquals(403, assertFailsWith<EngineException> { qualified.dispatch(owner, "history-update", sample) }.status)
        assertEquals(409, assertFailsWith<EngineException> {
            qualified.dispatch(owner, "history-consent", jsonObject("enabled" to true, "historyBinding" to binding))
        }.status)
        val reenabled = qualified.dispatch(owner, "history-consent", jsonObject("enabled" to true, "historyBinding" to newBinding)) as HistoryConsentResult
        assertTrue(reenabled.historyConsent)
        assertEquals(newBinding, reenabled.historyBinding)
        assertEquals("history_binding_mismatch", assertFailsWith<EngineException> {
            qualified.dispatch(owner, "history-start", startRequest)
        }.reason)
        qualified.dispatch(owner, "disconnect", JsonObject())
        assertEquals(401, assertFailsWith<EngineException> { qualified.dispatch(owner, "history-update", sample) }.status)
        val replacementBinding = authorize(owner, identity.id)
        assertNotEquals(binding, replacementBinding)
        qualified.dispatch(owner, "history-consent", jsonObject("enabled" to true, "historyBinding" to replacementBinding))
        assertEquals("history_binding_mismatch", assertFailsWith<EngineException> {
            qualified.dispatch(owner, "history-start", startRequest)
        }.reason)
    }

    @Test fun historyConsentPersistsAcrossRefreshAndRestoreButBindingDoesNot(@TempDir dir: Path) {
        transport.historySupport = true
        val key = ByteArray(32) { it.toByte() }
        val store = openStore(dir, key)
        val verifier = HistoryMediaVerifier { ownerKey, mediaId, videoId ->
            HistoryMediaProof(ownerKey, mediaId, videoId, 60_000, now + 60_000, now, true, false)
        }
        val original = AccountService(transport, store, historyEnabled = true, historyVerifier = verifier,
            historyMonotonic = { now }) { now }
        val activation = original.dispatch(owner, "begin", JsonObject()) as ActivationState
        now += 5000
        original.dispatch(owner, "poll", jsonObject("handle" to activation.handle))
        val connected = original.dispatch(owner, "select", jsonObject("handle" to activation.handle, "identityId" to brand.id)) as AccountStatus
        val binding = assertNotNull(connected.historyBinding)
        original.dispatch(owner, "history-consent", jsonObject("enabled" to true, "historyBinding" to binding))
        assertTrue(store.load(owner.key)!!.historyConsent)
        now += 100_000
        original.dispatch(owner, "history", JsonObject())
        assertTrue(store.load(owner.key)!!.historyConsent)
        store.close()
        val restoredStore = openStore(dir, key)
        val restored = AccountService(transport, restoredStore, historyEnabled = true, historyVerifier = verifier) { now }
        val status = restored.dispatch(owner, "status", JsonObject()) as AccountStatus
        assertTrue(status.historyConsent)
        assertNotEquals(binding, status.historyBinding)
        restored.dispatch(owner, "history-consent", jsonObject("enabled" to false))
        assertFalse(restoredStore.load(owner.key)!!.historyConsent)
    }

    @Test fun failedDurableOptOutBlocksFurtherGrantUseInCurrentProcess(@TempDir dir: Path) {
        transport.historySupport = true
        val store = openStore(dir, ByteArray(32))
        val verifier = HistoryMediaVerifier { ownerKey, mediaId, videoId ->
            HistoryMediaProof(ownerKey, mediaId, videoId, 60_000, now + 60_000, now, true, false)
        }
        val current = AccountService(transport, store, historyEnabled = true, historyVerifier = verifier) { now }
        val attempt = current.dispatch(owner, "begin", JsonObject()) as ActivationState
        now += 5000
        current.dispatch(owner, "poll", jsonObject("handle" to attempt.handle))
        val connected = current.dispatch(owner, "select", jsonObject("handle" to attempt.handle, "identityId" to brand.id)) as AccountStatus
        current.dispatch(owner, "history-consent", jsonObject("enabled" to true, "historyBinding" to connected.historyBinding))
        store.close() // inject a durable write failure without real credential data
        assertEquals("account_store_unavailable", assertFailsWith<EngineException> {
            current.dispatch(owner, "history-consent", jsonObject("enabled" to false))
        }.reason)
        assertEquals("account_store_unavailable", assertFailsWith<EngineException> {
            current.dispatch(owner, "status", JsonObject())
        }.reason)
        assertTrue(transport.historyReports.isEmpty())
    }

    @Test fun optionalLinkPublisherReturnsRevisionAndRejectsConcurrentUnlink() {
        val attempt = begin()
        now += 5000
        poll(owner, attempt.handle)
        var published: AccountIdentity? = null
        val result = service.dispatch(owner, "select", jsonObject("handle" to attempt.handle, "identityId" to identity.id)) { verified, selected ->
            assertEquals(owner, verified)
            published = selected
            1000
        } as AccountStatus
        assertEquals(identity, published)
        assertEquals("connected", result.status)
        assertEquals("connected", status(owner.copy(linkedId = identity.id, linkRevision = 1000)).status)
        assertEquals("disconnected", status(owner.copy(linkedId = null, linkRevision = 1001)).status)
    }

    @Test fun persistedGrantRestoresAcrossRestartAndRotationBeforeUse(@TempDir dir: Path) {
        val key = ByteArray(32) { it.toByte() }
        val store = openStore(dir, key)
        val original = AccountService(transport, store) { now }
        val attempt = original.dispatch(owner, "begin", JsonObject()) as ActivationState
        now += 5000
        original.dispatch(owner, "poll", jsonObject("handle" to attempt.handle))
        original.dispatch(owner, "select", jsonObject("handle" to attempt.handle, "identityId" to identity.id))
        assertEquals(issuedConfiguration, store.load(owner.key)?.tokens?.configuration)
        store.close()
        val reopenedStore = openStore(dir, key)
        val restored = AccountService(transport, reopenedStore) { now }
        assertEquals("connected", (restored.dispatch(owner, "status", JsonObject()) as AccountStatus).status)
        assertEquals("disconnected", (restored.dispatch(other, "status", JsonObject()) as AccountStatus).status)
        now += 100_000
        transport.onBrowse = { assertEquals("refresh-2", reopenedStore.load(owner.key)?.tokens?.refresh) }
        restored.dispatch(owner, "history", JsonObject())
        assertEquals("refresh-2", reopenedStore.load(owner.key)?.tokens?.refresh)
        assertEquals("access-2", transport.browseAccess)
        restored.dispatch(owner, "disconnect", JsonObject())
        assertNull(reopenedStore.load(owner.key))
    }

    @Test fun playlistMembershipOptInReadbackAndUnknownPlaylistProtection() {
        val actions = AccountService(transport, writesEnabled = true) { now }
        val attempt = actions.dispatch(owner, "begin", JsonObject()) as ActivationState
        now += 5000
        actions.dispatch(owner, "poll", jsonObject("handle" to attempt.handle))
        val connected = actions.dispatch(owner, "select", jsonObject("handle" to attempt.handle, "identityId" to brand.id)) as AccountStatus
        assertTrue(connected.capabilities.write)
        val request = jsonObject("videoId" to "11111111111", "playlistId" to "WL")
        val membership = actions.dispatch(owner, "playlist-membership", request)
        assertEquals(mapOf("playlists" to listOf(PlaylistMembership("WL","Watch Later", false))), membership)
        assertEquals("yt-page:987654321", transport.playlistIdentity)
        actions.dispatch(owner, "playlist-add", request)
        assertEquals(1, transport.playlistWrites)
        assertTrue(transport.selected)
        actions.dispatch(owner, "playlist-add", request)
        assertEquals(1, transport.playlistWrites)
        assertEquals(403, assertFailsWith<EngineException> {
            actions.dispatch(owner, "playlist-remove", jsonObject("videoId" to "11111111111", "playlistId" to "FOREIGN"))
        }.status)
        actions.dispatch(owner, "playlist-remove", request)
        assertEquals(2, transport.playlistWrites)
        assertFalse(transport.selected)
        transport.throwAfterPlaylistWrite = true
        actions.dispatch(owner, "playlist-add", request)
        assertEquals(3, transport.playlistWrites)
        assertTrue(transport.selected)
        transport.ignorePlaylistWrite = true
        assertEquals("playlist_edit_unverified", assertFailsWith<EngineException> {
            actions.dispatch(owner, "playlist-remove", request)
        }.reason)
        assertEquals(4, transport.playlistWrites)
        assertEquals(403, assertFailsWith<EngineException> {
            service.dispatch(owner, "playlist-membership", request)
        }.status)
    }

    private fun begin(value: AccountOwner = owner) = service.dispatch(value, "begin", JsonObject()) as ActivationState
    private fun poll(value: AccountOwner, handle: String) = service.dispatch(value, "poll", jsonObject("handle" to handle)) as ActivationState
    private fun status(value: AccountOwner) = service.dispatch(value, "status", JsonObject()) as AccountStatus
    private fun select(value: AccountOwner, handle: String, id: String) =
        service.dispatch(value, "select", jsonObject("handle" to handle, "identityId" to id))
    private fun connect(value: AccountOwner, id: String) {
        val attempt = begin(value)
        now += 5000
        assertEquals("select", poll(value, attempt.handle).status)
        assertEquals("connected", (select(value, attempt.handle, id) as AccountStatus).status)
    }

    private inner class FixtureTransport : TVAccountTransport {
        val polls = mutableListOf<String>()
        var pollCalls = 0
        var refreshCalls = 0
        var receivedRefresh: String? = null
        var refreshConfiguration: DeviceConfig? = null
        var refreshFailure: EngineException? = null
        var browseAccess: String? = null
        var playlistIdentity: String? = null
        var playlistWrites = 0
        var selected = false
        var ignorePlaylistWrite = false
        var throwAfterPlaylistWrite = false
        var channelCount = 0
        var richSubscriptions = false
        var relatedIdentity: String? = null
        var historySupport = false
        var historyIdentity: String? = null
        val historyReports = mutableListOf<Pair<String, Pair<Long, Long>>>()
        var onBrowse: (() -> Unit)? = null

        override fun begin() = DeviceChallenge("device-code", "USER-CODE", "https://yt.be/activate", now + 300_000, 5000)
        override fun poll(deviceCode: String): TokenPoll {
            pollCalls++
            val state = if (polls.isEmpty()) "authorized" else polls.removeAt(0)
            return TokenPoll(state, if (state == "authorized") AccountTokens("access-1", "refresh-1", now + 120_000, "123456789012345678901", issuedConfiguration) else null)
        }
        override fun refresh(refreshToken: String, configuration: DeviceConfig): AccountTokens {
            refreshCalls++
            receivedRefresh = refreshToken
            refreshConfiguration = configuration
            refreshFailure?.let { throw it }
            return AccountTokens("access-${refreshCalls+1}", "refresh-${refreshCalls+1}", now + 120_000, "123456789012345678901", configuration)
        }
        override fun accounts(tokens: AccountTokens) = listOf(identity, brand)
        override val historyTrackingAvailable: Boolean get() = historySupport
        override fun historyPermission(tokens: AccountTokens, identity: AccountIdentity): HistoryPermission {
            historyIdentity = identity.id
            return HistoryPermission.ALLOWED
        }
        override fun prepareHistory(tokens: AccountTokens, identity: AccountIdentity, videoId: String, nonce: String, visitorData: String?) =
            HistoryTrackingContext(videoId, nonce, 60_000, "fixture-event", "fixture-visitor", "fixture-of")
        override fun beginHistory(tokens: AccountTokens, identity: AccountIdentity, context: HistoryTrackingContext, startMs: Long) {
            historyIdentity = identity.id
        }
        override fun reportHistory(tokens: AccountTokens, identity: AccountIdentity, context: HistoryTrackingContext, startMs: Long, endMs: Long) {
            historyIdentity = identity.id
            historyReports += identity.id to (startMs to endMs)
        }
        override fun playlistMembership(tokens: AccountTokens, identity: AccountIdentity, videoId: String): List<PlaylistMembership> {
            playlistIdentity = identity.id
            return listOf(PlaylistMembership("WL", "Watch Later", selected))
        }
        override fun setPlaylistMembership(tokens: AccountTokens, identity: AccountIdentity, videoId: String, playlistId: String, selected: Boolean) {
            playlistWrites++
            if (!ignorePlaylistWrite) this.selected = selected
            if (throwAfterPlaylistWrite) throw EngineException(503, "youtube_temporarily_unavailable")
        }
        override fun browse(tokens: AccountTokens, identity: AccountIdentity, browseId: String?, continuation: String?, guide: Boolean,
                            visitorData: String?): JsonObject {
            browseAccess = tokens.access
            onBrowse?.invoke()
            if (continuation != null) return JsonParser.parseString("""{"continuationContents":{"sectionListContinuation":{
                "contents":[${shelf("Next shelf", "33333333333")}]}}}""").asJsonObject
            if (browseId == "FEhistory") return wrap("""{"gridRenderer":{"items":[${video("44444444444")},${video("55555555555")}]}}""")
            if (browseId == "FEsubscriptions" && richSubscriptions) {
                fun channel(index: Int) = """{"tabRenderer":{"title":"Channel $index","endpoint":{"browseEndpoint":{"browseId":"UC${index.toString().padStart(22,'0')}"}}}}"""
                val relevant = """{"shelfRenderer":{"title":{"simpleText":"Most relevant"},"content":{"horizontalListRenderer":{"items":[${video("11111111111")},${video("22222222222")}]}}}}"""
                val latest = """{"shelfRenderer":{"content":{"horizontalListRenderer":{"items":[${video("33333333333")},${video("44444444444")},${video("55555555555")}]}}}}"""
                val trailing = """{"shelfRenderer":{"content":{"horizontalListRenderer":{"items":[${video("77777777777")},${video("88888888888")}]}}}}"""
                val shorts = """{"shelfRenderer":{"tvhtml5ShelfRendererType":"TVHTML5_SHELF_RENDERER_TYPE_SHORTS","content":{"horizontalListRenderer":{"items":[${video("66666666666")}]}}}}"""
                val all = """{"tabRenderer":{"endpoint":{"browseEndpoint":{"browseId":"FEsubscriptions"}},"content":{"tvSurfaceContentRenderer":{"content":{"sectionListRenderer":{"contents":[$relevant,$latest,$trailing,$shorts]}}}}}}"""
                return JsonParser.parseString("""{"contents":{"tvBrowseRenderer":{"content":{"tvSecondaryNavRenderer":{"sections":[{"tvSecondaryNavSectionRenderer":{"tabs":[$all,${channel(1)},${channel(1)},${channel(2)}]}}]}}}}}""").asJsonObject
            }
            if (browseId == "FEsubscriptions" && channelCount > 0) {
                val tabs = (1..channelCount).joinToString(",") { index -> """{"tabRenderer":{"title":"Channel $index","endpoint":{"browseEndpoint":{"browseId":"UC${index.toString().padStart(22,'0')}"}}}}""" }
                return JsonParser.parseString("""{"contents":{"tvBrowseRenderer":{"content":{"tvSecondaryNavRenderer":{"sections":[
                    {"tvSecondaryNavSectionRenderer":{"tabs":[$tabs]}}]}}}}}""").asJsonObject
            }
            return wrap("""{"sectionListRenderer":{"contents":[${shelf("First shelf","11111111111")},${shelf("Second shelf","22222222222")}],
                "continuations":[{"nextContinuationData":{"continuation":"upstream-token"}}]}}""")
        }
        override fun related(tokens: AccountTokens, identity: AccountIdentity, videoId: String?, continuation: String?, visitorData: String?): JsonObject {
            relatedIdentity = identity.id
            if (continuation != null) return JsonParser.parseString("""{"continuationContents":{"horizontalListContinuation":{
                "items":[${video("33333333333")}]}}}""").asJsonObject
            return JsonParser.parseString("""{"contents":{"singleColumnWatchNextResults":{"pivot":{"sectionListRenderer":{"contents":[
                {"shelfRenderer":{"title":{"simpleText":"Recommended"},"content":{"horizontalListRenderer":{"items":[${video("11111111111")}],
                  "continuations":[{"nextContinuationData":{"continuation":"related-next"}}]}}}},
                {"shelfRenderer":{"title":{"simpleText":" "},"content":{"horizontalListRenderer":{"items":[${video("22222222222")}]}}}}
                ]}}}}}""").asJsonObject
        }
        private fun wrap(content: String) = JsonParser.parseString("""{"contents":{"tvBrowseRenderer":{"content":{"tvSurfaceContentRenderer":{"content":$content}}}}}""").asJsonObject
        private fun shelf(title: String, id: String) =
            """{"shelfRenderer":{"title":{"simpleText":"$title"},"content":{"horizontalListRenderer":{"items":[${video(id)}]}}}}"""
        private fun video(id: String) = """{"gridVideoRenderer":{"videoId":"$id","title":{"simpleText":"Video $id"}}}"""
    }
}
