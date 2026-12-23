package home.nuvio.onetube

import com.google.gson.JsonObject
import com.liskovsoft.mediaserviceinterfaces.data.MediaGroup
import com.liskovsoft.mediaserviceinterfaces.data.MediaItem
import com.liskovsoft.youtubeapi.browse.v2.AccountBrowseProjection
import java.util.UUID
import java.security.MessageDigest
import java.util.Base64
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Semaphore
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

internal data class AccountOwnerKey(val user: UUID, val slot: Int, val profile: UUID)
internal data class AccountOwner(val key: AccountOwnerKey, val linkedId: String?, val linkRevision: Long)

internal data class AccountCapabilities(val browse: Boolean = true, val write: Boolean = false, val history: Boolean = false)
internal data class AccountStatus(
    val status: String,
    val identity: AccountIdentity? = null,
    val capabilities: AccountCapabilities,
    val historyConsent: Boolean = false,
    val historyBinding: String? = null,
)
internal data class HistoryConsentResult(val historyConsent: Boolean, val historyBinding: String? = null)
internal data class ActivationState(val status: String, val handle: String, val userCode: String? = null,
                                    val verificationUrl: String? = null, val expiresAt: Long? = null,
                                    val pollIntervalMs: Long? = null, val identities: List<AccountIdentity>? = null)

/** One server-owned account session per verified Nuvio profile. Durable storage is explicit opt-in. */
internal class AccountService(private val transport: TVAccountTransport?, private val store: EncryptedAccountStore? = null,
                              private val writesEnabled: Boolean = false,
                              private val historyEnabled: Boolean = false,
                              private val historyVerifier: HistoryMediaVerifier? = null,
                              private val historyMonotonic: () -> Long = { System.nanoTime() / 1_000_000L },
                              private val now: () -> Long = System::currentTimeMillis) {
    private data class Pending(
        val handle: String,
        val challenge: DeviceChallenge,
        val linkRevision: Long,
        val linkedId: String?,
        var intervalMs: Long,
        var nextPoll: Long,
        var tokens: AccountTokens? = null,
        var identities: List<AccountIdentity>? = null,
    )
    private data class Grant(
        var tokens: AccountTokens,
        val identity: AccountIdentity,
        var linkedRevision: Long,
        var linked: Boolean,
        var historyConsent: Boolean = false,
        var historyBinding: String = UUID.randomUUID().toString(),
        var pendingRotation: AccountTokens? = null,
        var forceRefreshPending: Boolean = false,
        var visitorData: String? = null,
        val cursors: LinkedHashMap<String, Cursor> = linkedMapOf(),
        val channelSlices: LinkedHashMap<String, ChannelSlice> = linkedMapOf(),
        var history: AccountHistoryTracker? = null,
        var touched: Long,
    )
    private data class Cursor(val token: String, val type: Int, val grouped: Boolean,
                              val filter: String?, val expires: Long, val seen: Set<String>)
    private data class ChannelSlice(val remaining: List<VideoCard>, val expires: Long)

    private val pending = ConcurrentHashMap<AccountOwnerKey, Pending>()
    private val grants = ConcurrentHashMap<AccountOwnerKey, Grant>()
    private val pendingHistoryRevocations = ConcurrentHashMap.newKeySet<AccountOwnerKey>()
    private val pendingSlots = Semaphore(32)
    private val locks = Array(32) { ReentrantLock() }
    private val maxGrants = Semaphore(32)
    private val capabilities = AccountCapabilities(transport != null, transport != null && writesEnabled,
        historyEnabled && historyVerifier != null && transport?.historyTrackingAvailable == true)

    private fun lock(key: AccountOwnerKey) = locks[((31 * key.user.hashCode() + key.slot) and Int.MAX_VALUE) % locks.size]

    fun dispatch(owner: AccountOwner, action: String, args: JsonObject,
                 publishLink: ((AccountOwner, AccountIdentity) -> Long)? = null): Any =
        dispatchVerified(owner.key, action, args, { owner }, publishLink)

    fun dispatchVerified(key: AccountOwnerKey, action: String, args: JsonObject,
                         verify: () -> AccountOwner, publishLink: ((AccountOwner, AccountIdentity) -> Long)? = null): Any {
        sweepExpired()
        return lock(key).withLock {
            // Re-read authoritative profile/link metadata inside the per-slot lock
            // so prior snapshots cannot evict a newly replaced profile's grant.
            val owner = verify()
            if (owner.key != key) throw EngineException(403, "invalid_profile")
            // Disconnect is also the explicit recovery action for a damaged record.
            if (action == "disconnect") {
                removePending(key)
                removeGrant(key, deletePersistent = true)
                return@withLock status(key)
            }
            // A profile-scoped revocation may not depend on Google, a PIN,
            // or readable link metadata. The response exposes no grant details.
            if (action == "history-consent" && !historyConsentValue(args)) return@withLock revokeHistoryConsent(key)
            // If a durable opt-out previously failed, never restore or serve
            // an older opted-in record. Retry the revocation before any use.
            if (pendingHistoryRevocations.contains(key)) revokeHistoryConsent(key)
            if (transport != null) restore(owner)
            reconcile(owner)
            grants[key]?.let { grant ->
                if (owner.linkedId == null && !grant.linked && publishLink != null)
                    synchronizeLink(owner, grant, publishLink)
            }
            if (action == "status") return@withLock status(key)
            if (transport == null) throw EngineException(503, "youtube_account_disabled")
            when (action) {
                "begin" -> begin(owner, transport)
                "poll" -> poll(owner, args.requiredText("handle", 40), transport)
                "select" -> select(owner, args.requiredText("handle", 40), args.requiredText("identityId", 160), publishLink)
                "cancel" -> {
                    checkPending(key, args.requiredText("handle", 40))
                    removePending(key)
                    status(key)
                }
                "home", "history", "subscriptions", "channels", "playlists", "playlist", "related", "more" ->
                    browse(owner, action, args, transport)
                "playlist-membership", "playlist-add", "playlist-remove" ->
                    playlistMembership(owner, action, args, transport)
                "history-start", "history-update", "history-stop" -> history(owner, action, args, transport)
                "history-consent" -> enableHistoryConsent(owner, args)
                else -> throw EngineException(404, "unsupported_account_action")
            }
        }
    }

    private fun reconcile(owner: AccountOwner) {
        val key = owner.key
        // A replacement UUID in the same verified slot cannot inherit the old grant.
        (pending.keys + grants.keys).filter { it.user == key.user && it.slot == key.slot && it.profile != key.profile }.forEach {
            removePending(it)
            removeGrant(it, deletePersistent = true)
        }
        pending[key]?.let {
            if (it.linkRevision != owner.linkRevision || it.linkedId != owner.linkedId) removePending(key)
        }
        grants[key]?.let { grant ->
            if (owner.linkRevision < grant.linkedRevision) throw EngineException(409, "linked_identity_unverified")
            val mismatch = owner.linkedId?.let { link -> link != grant.identity.id }
                ?: (grant.linked || owner.linkRevision > grant.linkedRevision)
            if (mismatch) removeGrant(key, deletePersistent = true)
            else if (now() - grant.touched > 24 * 60 * 60_000L && grant.pendingRotation == null) removeGrant(key)
            else if (owner.linkedId == grant.identity.id && (!grant.linked || owner.linkRevision > grant.linkedRevision))
                markLinked(owner.key, grant, owner.linkRevision)
        }
    }

    private fun restore(owner: AccountOwner) {
        val persistent = store ?: return
        persistent.deleteReplacedProfiles(owner.key)
        if (grants.containsKey(owner.key)) return
        val saved = persistent.load(owner.key) ?: return
        if (owner.linkRevision < saved.linkRevision) throw EngineException(409, "linked_identity_unverified")
        val mismatch = owner.linkedId?.let { it != saved.identity.id } ?: (saved.linked || owner.linkRevision > saved.linkRevision)
        if (mismatch) {
            persistent.delete(owner.key)
            return
        }
        if (!maxGrants.tryAcquire()) throw EngineException(429, "account_session_busy")
        grants[owner.key] = Grant(saved.tokens, saved.identity, saved.linkRevision, saved.linked,
            historyConsent = saved.historyConsent, touched = now())
    }

    private fun sweepExpired() {
        val cutoff = now()
        (pending.keys + grants.keys).distinct().forEach { key ->
            val guard = lock(key)
            if (guard.tryLock()) {
                try {
                    // Keep terminal activation handles briefly so poll reports expiry.
                    if (pending[key]?.let { it.challenge.expiresAt + 30_000L <= cutoff } == true) removePending(key)
                    if (grants[key]?.let { cutoff - it.touched > 24 * 60 * 60_000L && it.pendingRotation == null } == true) removeGrant(key)
                } finally { guard.unlock() }
            }
        }
    }

    private fun status(key: AccountOwnerKey): AccountStatus {
        val grant = grants[key]
        return AccountStatus(if (transport == null) "disabled" else if (grant != null) "connected" else "disconnected",
            grant?.identity, capabilities, grant?.historyConsent == true, grant?.historyBinding)
    }

    private fun begin(owner: AccountOwner, transport: TVAccountTransport): ActivationState {
        if (grants.containsKey(owner.key)) throw EngineException(409, "already_connected")
        pending[owner.key]?.let {
            if (it.challenge.expiresAt > now()) return activation(it)
            removePending(owner.key)
        }
        if (!pendingSlots.tryAcquire()) throw EngineException(429, "activation_busy")
        try {
            val challenge = transport.begin()
            return Pending(UUID.randomUUID().toString(), challenge, owner.linkRevision, owner.linkedId,
                challenge.intervalMs, now() + challenge.intervalMs).let { pending[owner.key] = it; activation(it) }
        } catch (e: Exception) {
            pendingSlots.release()
            throw e
        }
    }

    private fun poll(owner: AccountOwner, handle: String, transport: TVAccountTransport): ActivationState {
        val current = checkPending(owner.key, handle)
        if (current.challenge.expiresAt <= now()) return terminal(owner.key, handle, "expired")
        if (current.identities != null || now() < current.nextPoll) return activation(current)
        if (current.tokens == null) {
            val result = try { transport.poll(current.challenge.deviceCode) }
            catch (e: EngineException) {
                if (e.status !in setOf(429, 503)) throw e
                TokenPoll("retry")
            }
            when (result.outcome) {
                "pending" -> current.nextPoll = now() + current.intervalMs
                "slow_down" -> {
                    current.intervalMs = minOf(current.intervalMs + 5000, 60_000)
                    current.nextPoll = now() + current.intervalMs
                }
                "retry" -> {
                    current.intervalMs = minOf(current.intervalMs * 2, 60_000)
                    current.nextPoll = now() + current.intervalMs
                }
                "denied", "expired" -> return terminal(owner.key, handle, result.outcome)
                "authorized" -> current.tokens = result.tokens ?: unavailable()
                else -> unavailable()
            }
        }
        if (now() >= current.challenge.expiresAt) return terminal(owner.key, handle, "expired")
        current.tokens?.let { tokens ->
            current.nextPoll = now() + current.intervalMs
            val identities = transport.accounts(tokens)
            current.identities = identities.filter { owner.linkedId == null || it.id == owner.linkedId }.take(30)
            if (current.identities.isNullOrEmpty()) {
                removePending(owner.key)
                throw EngineException(409, "linked_identity_mismatch")
            }
        }
        return activation(current)
    }

    private fun activation(value: Pending) = ActivationState(
        if (value.identities == null) "pending" else "select", value.handle,
        value.challenge.userCode, value.challenge.verificationUrl, value.challenge.expiresAt,
        maxOf(1000, value.nextPoll - now()), value.identities
    )

    private fun terminal(key: AccountOwnerKey, handle: String, result: String): ActivationState {
        removePending(key)
        return ActivationState(result, handle)
    }

    private fun checkPending(key: AccountOwnerKey, handle: String): Pending =
        pending[key]?.takeIf { it.handle == handle } ?: throw EngineException(404, "activation_not_found")

    private fun select(owner: AccountOwner, handle: String, identityId: String,
                       publishLink: ((AccountOwner, AccountIdentity) -> Long)?): AccountStatus {
        val current = checkPending(owner.key, handle)
        if (now() >= current.challenge.expiresAt) throw EngineException(409, "activation_expired")
        val tokens = current.tokens ?: throw EngineException(409, "authorization_pending")
        val identity = current.identities?.singleOrNull { it.id == identityId } ?: throw EngineException(400, "invalid_identity")
        if (owner.linkedId != null && owner.linkedId != identity.id) throw EngineException(409, "linked_identity_mismatch")
        if (!maxGrants.tryAcquire()) throw EngineException(429, "account_session_busy")
        val grant = Grant(tokens, identity, owner.linkRevision, owner.linkedId != null, touched = now())
        try {
            store?.save(owner.key, StoredAccountGrant(tokens, identity, grant.linkedRevision, grant.linked, grant.historyConsent))
            grants[owner.key] = grant
        } catch (e: Exception) {
            maxGrants.release()
            throw e
        }
        removePending(owner.key)
        // A failed or ambiguous link RPC must never discard an issued grant.
        // The next proven request can reconcile it from the authoritative metadata.
        if (!grant.linked && publishLink != null) synchronizeLink(owner, grant, publishLink)
        return status(owner.key)
    }

    private fun synchronizeLink(owner: AccountOwner, grant: Grant, publishLink: (AccountOwner, AccountIdentity) -> Long) {
        val revision = publishLink(owner, grant.identity)
        markLinked(owner.key, grant, revision)
    }

    private fun markLinked(key: AccountOwnerKey, grant: Grant, revision: Long) {
        if (revision < grant.linkedRevision) throw EngineException(409, "linked_identity_unverified")
        val tokens = grant.pendingRotation ?: grant.tokens
        store?.save(key, StoredAccountGrant(tokens, grant.identity, revision, linked = true, historyConsent = grant.historyConsent))
        grant.tokens = tokens
        grant.pendingRotation = null
        grant.linkedRevision = revision
        grant.linked = true
    }

    private fun removePending(key: AccountOwnerKey) {
        if (pending.remove(key) != null) pendingSlots.release()
    }

    private fun removeGrant(key: AccountOwnerKey, deletePersistent: Boolean = false) {
        if (grants.remove(key) != null) maxGrants.release()
        if (deletePersistent) {
            store?.delete(key)
            pendingHistoryRevocations.remove(key)
        }
    }

    private fun ensureToken(owner: AccountOwner, grant: Grant, transport: TVAccountTransport, force: Boolean = false) {
        grant.pendingRotation?.let {
            persistRotation(owner.key, grant, it)
            if (grant.tokens.expiresAt > now() + 60_000L) return
        }
        if (!force && !grant.forceRefreshPending && grant.tokens.expiresAt > now() + 60_000L) return
        try {
            val refresh = grant.tokens.refresh ?: throw EngineException(409, "youtube_grant_unverified")
            val tokens = transport.refresh(refresh, grant.tokens.configuration)
            if (tokens.configuration != grant.tokens.configuration ||
                (grant.tokens.subject != null && tokens.subject != null && grant.tokens.subject != tokens.subject))
                throw EngineException(409, "youtube_grant_unverified")
            val next = tokens.copy(refresh = tokens.refresh ?: refresh, subject = tokens.subject ?: grant.tokens.subject)
            // Persist a rotated refresh credential before accepting it for any read.
            // If disk write fails, retain the issued tokens privately and retry
            // persistence before the next operation rather than redeeming the old grant.
            grant.pendingRotation = next
            persistRotation(owner.key, grant, next)
        } catch (e: EngineException) {
            if (e.reason == "youtube_grant_revoked") removeGrant(owner.key, deletePersistent = true)
            throw e
        }
    }

    private fun persistRotation(owner: AccountOwnerKey, grant: Grant, tokens: AccountTokens) {
        store?.save(owner, StoredAccountGrant(tokens, grant.identity, grant.linkedRevision, grant.linked, grant.historyConsent))
        grant.tokens = tokens
        grant.pendingRotation = null
        grant.forceRefreshPending = false
    }

    private fun <T> accountRead(owner: AccountOwner, grant: Grant, transport: TVAccountTransport, read: () -> T): T {
        ensureToken(owner, grant, transport)
        try { return read() }
        catch (e: EngineException) {
            if (e.status != 401 || e.reason != "youtube_reauthorize") throw e
        }
        ensureToken(owner, grant, transport, force = true)
        return read()
    }

    private fun history(owner: AccountOwner, action: String, args: JsonObject, transport: TVAccountTransport): Any {
        if (!capabilities.history || !historyEnabled)
            throw EngineException(403, "history_reporting_disabled")
        val verifier = historyVerifier ?: throw EngineException(403, "history_reporting_disabled")
        val grant = grants[owner.key] ?: throw EngineException(401, "youtube_not_connected")
        if (action != "history-stop" && !grant.historyConsent) throw EngineException(403, "history_consent_required")
        if (action == "history-start" && args.requiredText("historyBinding", 36) != grant.historyBinding)
            throw EngineException(409, "history_binding_mismatch")
        grant.touched = now()
        // This state belongs to the selected immutable grant and disappears
        // automatically when it is disconnected, replaced or revoked.
        val tracker = grant.history ?: run {
            if (action != "history-start") throw EngineException(404, "history_session_not_found")
            AccountHistoryTracker(owner.key, verifier, now, historyMonotonic).also { grant.history = it }
        }
        if (action == "history-stop") return tracker.stop(args)
        val operations = object : HistoryOperations {
            override fun permission() = accountRead(owner, grant, transport) { transport.historyPermission(grant.tokens, grant.identity) }
            override fun prepare(videoId: String, nonce: String) = accountRead(owner, grant, transport) {
                transport.prepareHistory(grant.tokens, grant.identity, videoId, nonce, grant.visitorData)
            }
            override fun begin(context: HistoryTrackingContext, startMs: Long) = historyWrite(grant) {
                transport.beginHistory(grant.tokens, grant.identity, context, startMs)
            }
            override fun report(context: HistoryTrackingContext, startMs: Long, endMs: Long) = historyWrite(grant) {
                transport.reportHistory(grant.tokens, grant.identity, context, startMs, endMs)
            }
        }
        return if (action == "history-start") tracker.start(args, operations) else tracker.update(args, operations)
    }

    private fun historyWrite(grant: Grant, write: () -> Unit) {
        try { write() }
        catch (e: EngineException) {
            // Never replay an ambiguous mutation. A later authenticated read
            // on a new actual playback can refresh a rejected access token.
            if (e.reason == "youtube_reauthorize") grant.forceRefreshPending = true
            throw e
        }
    }

    private fun enableHistoryConsent(owner: AccountOwner, args: JsonObject): HistoryConsentResult {
        if (!capabilities.history) throw EngineException(403, "history_reporting_disabled")
        val grant = grants[owner.key] ?: throw EngineException(401, "youtube_not_connected")
        if (args.requiredText("historyBinding", 36) != grant.historyBinding) throw EngineException(409, "history_binding_mismatch")
        if (!grant.historyConsent) {
            val tokens = grant.pendingRotation ?: grant.tokens
            // Opt-in is acknowledged only after durable persistence. A new
            // account grant never inherits an earlier identity's preference.
            store?.save(owner.key, StoredAccountGrant(tokens, grant.identity, grant.linkedRevision, grant.linked, historyConsent = true))
            grant.tokens = tokens
            grant.pendingRotation = null
            grant.historyConsent = true
            grant.history = null
        }
        return HistoryConsentResult(true, grant.historyBinding)
    }

    private fun revokeHistoryConsent(key: AccountOwnerKey): HistoryConsentResult {
        pendingHistoryRevocations.add(key)
        val grant = grants[key]
        if (grant != null) {
            // Revoke in this process before any potentially failing disk write.
            // A failed persistence is reported to the caller, never as success.
            grant.history = null
            grant.historyConsent = false
            // Even re-enabling consent for the same Google grant must not
            // resurrect a stale browser's already-open playback lease.
            grant.historyBinding = UUID.randomUUID().toString()
            val tokens = grant.pendingRotation ?: grant.tokens
            store?.save(key, StoredAccountGrant(tokens, grant.identity, grant.linkedRevision, grant.linked, historyConsent = false))
            grant.tokens = tokens
            grant.pendingRotation = null
        } else {
            // Proof-only revocation may address a stored, not-yet-restored grant.
            store?.load(key)?.let { saved -> if (saved.historyConsent) store.save(key, saved.copy(historyConsent = false)) }
        }
        pendingHistoryRevocations.remove(key)
        return HistoryConsentResult(false, grant?.historyBinding)
    }

    private fun playlistMembership(owner: AccountOwner, action: String, args: JsonObject, transport: TVAccountTransport): Map<String, List<PlaylistMembership>> {
        if (!writesEnabled) throw EngineException(403, "playlist_management_disabled")
        val grant = grants[owner.key] ?: throw EngineException(401, "youtube_not_connected")
        val video = args.requiredText("videoId", 11).takeIf { it.matches(Regex("[A-Za-z0-9_-]{11}")) }
            ?: throw EngineException(400, "invalid_video")
        val playlist = if (action == "playlist-membership") null else args.requiredText("playlistId", 100)
            .takeIf { it.matches(Regex("[A-Za-z0-9_-]+")) } ?: throw EngineException(400, "invalid_playlist")
        grant.touched = now()
        val previous = accountRead(owner, grant, transport) { transport.playlistMembership(grant.tokens, grant.identity, video) }
        if (playlist == null) return mapOf("playlists" to previous)
        val selected = action == "playlist-add"
        val known = previous.singleOrNull { it.playlistId == playlist } ?: throw EngineException(403, "playlist_not_editable")
        if (known.selected == selected) return mapOf("playlists" to previous)
        // A timeout is ambiguous. Do not replay a mutation; use readback to see
        // whether the selected membership state was reached.
        try { transport.setPlaylistMembership(grant.tokens, grant.identity, video, playlist, selected) }
        catch (_: EngineException) { /* Read back once even when the write result is ambiguous. */ }
        val updated = try {
            accountRead(owner, grant, transport) { transport.playlistMembership(grant.tokens, grant.identity, video) }
        } catch (_: Exception) {
            throw EngineException(409, "playlist_edit_unverified")
        }
        if (updated.singleOrNull { it.playlistId == playlist }?.selected != selected)
            throw EngineException(409, "playlist_edit_unverified")
        return mapOf("playlists" to updated)
    }

    private fun browse(owner: AccountOwner, action: String, args: JsonObject, transport: TVAccountTransport): Page {
        val grant = grants[owner.key] ?: throw EngineException(401, "youtube_not_connected")
        // A read-back of a reported watch must use the same grant that sent
        // it, even if another device has since relinked or revoked consent.
        // Existing History browsing without a binding remains supported.
        if (action == "history" && args.has("historyBinding") && args.requiredText("historyBinding", 36) != grant.historyBinding)
            throw EngineException(409, "history_binding_mismatch")
        grant.touched = now()
        grant.cursors.entries.removeIf { it.value.expires <= now() }

        val handle = if (action == "more") args.requiredText("continuation", 40) else null
        grant.channelSlices.entries.removeIf { it.value.expires <= now() }
        handle?.let { key ->
            grant.channelSlices[key]?.let { slice ->
                val page = channelPage(grant, slice.remaining)
                grant.channelSlices.remove(key)
                return page
            }
        }
        val previous = handle?.let { grant.cursors[it] ?: throw EngineException(404, "continuation_not_found") }
        val filter = previous?.filter ?: action
        val type = previous?.type ?: when (action) {
            "home" -> MediaGroup.TYPE_HOME
            "history" -> MediaGroup.TYPE_HISTORY
            "subscriptions" -> MediaGroup.TYPE_SUBSCRIPTIONS
            "related" -> MediaGroup.TYPE_SUGGESTIONS
            "channels", "playlist" -> MediaGroup.TYPE_CHANNEL_UPLOADS
            "playlists" -> MediaGroup.TYPE_USER_PLAYLISTS
            else -> throw EngineException(400, "invalid_request")
        }
        val grouped = previous?.grouped ?: (action == "home" ||
            (action == "related" && (!args.has("grouped") || relatedGrouped(args))))
        val relatedVideoId = if (action == "related") args.requiredText("videoId", 11)
            .takeIf { it.matches(Regex("[A-Za-z0-9_-]{11}")) } ?: throw EngineException(400, "invalid_video") else null
        val browseId = if (previous != null) null else when (action) {
            "home" -> "FEwhat_to_watch"
            "history" -> "FEhistory"
            "subscriptions", "channels" -> "FEsubscriptions"
            "playlists" -> "FEplaylist_aggregation"
            "related" -> null
            "playlist" -> "VL" + args.requiredText("playlistId", 100).takeIf { it.matches(Regex("[A-Za-z0-9_-]+")) }
                .let { it ?: throw EngineException(400, "invalid_playlist") }
            else -> throw EngineException(400, "invalid_request")
        }
        var sections: SubscriptionSections? = null
        val projection = try {
            var result = accountRead(owner, grant, transport) {
                if (filter == "related") transport.related(grant.tokens, grant.identity, relatedVideoId, previous?.token, grant.visitorData)
                else transport.browse(grant.tokens, grant.identity, browseId, previous?.token,
                    visitorData = grant.visitorData.takeIf { filter == "home" })
            }
            if (filter == "home")
                result.obj("responseContext")?.text("visitorData")?.takeIf { printableToken(it, 4096) }?.let { grant.visitorData = it }
            if (action == "subscriptions" && args.has("sections")) {
                val requested = args.get("sections")
                if (!requested.isJsonPrimitive || !requested.asJsonPrimitive.isBoolean) throw EngineException(400, "invalid_request")
                if (requested.asBoolean) sections = optionalSubscriptionSections {
                    val rich = AccountBrowseProjection.subscriptions(result)
                    fun cards(items: List<MediaItem>) = items.mapNotNull(::toAccountCard).distinctBy(::cardKey)
                    val channels = cards(rich.channels).filter { it.kind == "CHANNEL" }
                    if (channels.size > 5000) throw EngineException(502, "channel_list_too_large")
                    SubscriptionSections(cards(rich.relevant).take(40), cards(rich.latest).take(100),
                        cards(rich.shorts).filter { it.kind == "VIDEO" }.map { it.copy(isShorts = true) }.take(40),
                        cards(rich.topChannels).filter { it.kind == "CHANNEL" }.take(40),
                        channelPage(grant, channels.sortedBy { it.title.lowercase() }))
                }
            }
            if (action == "channels") {
                val channels = AccountBrowseProjection.channels(result)
                if (channels.groups.any { group -> group.mediaItems.orEmpty().mapNotNull(::toAccountCard).any { it.kind == "CHANNEL" } }) channels
                else {
                    result = accountRead(owner, grant, transport) { transport.browse(grant.tokens, grant.identity, null, null, guide = true) }
                    AccountBrowseProjection.guide(result)
                }
            } else if (previous != null) AccountBrowseProjection.continuation(result, type)
            else if (filter == "related") AccountBrowseProjection.related(result)
            else AccountBrowseProjection.initial(result, type)
        } catch (e: EngineException) { throw e }
        catch (_: Exception) { throw EngineException(502, "youtube_response_unsupported") }
        val page = project(grant, projection, type, grouped, filter, previous?.seen.orEmpty())
        // Retryable errors preserve the existing cursor.
        if (handle != null) grant.cursors.remove(handle)
        return if (sections == null) page else page.copy(sections = sections)
    }

    private fun project(grant: Grant, result: AccountBrowseProjection.Result, type: Int, grouped: Boolean,
                        filter: String?, seen: Set<String>): Page {
        if (filter == "channels") {
            val channels = result.groups.flatMap { it.mediaItems.orEmpty() }.mapNotNull(::toAccountCard)
                .filter { it.kind == "CHANNEL" }.distinctBy(::cardKey)
            // The TV account tab/guide response is bounded by the transport.
            // Return its complete channel list via scoped local pages, never a
            // silently shortened first 100. Oversized lists fail explicitly.
            if (channels.size > 5000) throw EngineException(502, "channel_list_too_large")
            return channelPage(grant, channels)
        }
        val rows = if (grouped) result.groups.take(20).mapNotNull { group ->
            val cards = group.mediaItems.orEmpty().mapNotNull(::toAccountCard).distinctBy(::cardKey).take(40)
            cards.takeIf { it.isNotEmpty() }?.let {
                val title = group.title.orEmpty().take(250).ifBlank { if (filter == "related") "Suggestions" else "" }
                FeedRow(title, it,
                    cursor(grant, group.nextPageKey, type, false, filter, seen))
            }
        } else emptyList()
        val cards = (if (grouped) rows.flatMap { it.items } else result.groups.flatMap { it.mediaItems.orEmpty() }.mapNotNull(::toAccountCard))
            .filter { filter != "playlists" || it.kind == "PLAYLIST" }.filter { filter != "channels" || it.kind == "CHANNEL" }
            .distinctBy(::cardKey).take(100).toMutableList()
        if (filter == "playlists" && grouped == false && seen.isEmpty() && cards.none { it.playlistId == "WL" }) {
            cards.add(0, VideoCard("PLAYLIST", null, "WL", null, "Watch Later", null, null, null, false, false))
        }
        val continuation = result.continuation ?: if (filter == "related" && !grouped)
            result.groups.firstNotNullOfOrNull { it.nextPageKey?.takeIf(String::isNotBlank) } else null
        return Page(cards, cursor(grant, continuation, type, grouped, filter, seen), rows)
    }

    private fun channelPage(grant: Grant, cards: List<VideoCard>): Page {
        val remaining = cards.drop(100)
        val handle = if (remaining.isEmpty()) null else UUID.randomUUID().toString()
        if (handle != null) {
            reserveCursor(grant)
            grant.channelSlices[handle] = ChannelSlice(remaining, now() + 300_000L)
        }
        return Page(cards.take(100), handle)
    }

    private fun cursor(grant: Grant, token: String?, type: Int, grouped: Boolean, filter: String?, seen: Set<String>): String? {
        if (token == null || !printableToken(token, 16384) || seen.size >= 64) return null
        val fingerprint = Base64.getUrlEncoder().withoutPadding().encodeToString(MessageDigest.getInstance("SHA-256").digest(token.toByteArray()))
        if (fingerprint in seen) return null
        reserveCursor(grant)
        return UUID.randomUUID().toString().also { grant.cursors[it] = Cursor(token, type, grouped, filter,
            now() + 300_000L, seen + fingerprint) }
    }

    private fun reserveCursor(grant: Grant) {
        while (grant.cursors.size + grant.channelSlices.size >= 64) {
            val browseKey = grant.cursors.keys.firstOrNull()
            val channelKey = grant.channelSlices.keys.firstOrNull()
            if (browseKey != null && (channelKey == null || grant.cursors.getValue(browseKey).expires <= grant.channelSlices.getValue(channelKey).expires))
                grant.cursors.remove(browseKey)
            else if (channelKey != null) grant.channelSlices.remove(channelKey)
            else break
        }
    }

    private fun cardKey(card: VideoCard) = card.videoId ?: card.playlistId ?: card.channelId

    private fun toAccountCard(item: MediaItem?): VideoCard? {
        if (item == null) return null
        val video = item.videoId?.takeIf { it.matches(Regex("[A-Za-z0-9_-]{11}")) }
        val playlist = item.playlistId?.takeIf { it.matches(Regex("[A-Za-z0-9_-]{1,100}")) }
        val channel = item.channelId?.takeIf { it.matches(Regex("UC[A-Za-z0-9_-]{22}")) }
        val kind = when {
            playlist != null && item.type == MediaItem.TYPE_PLAYLIST -> "PLAYLIST"
            video != null -> "VIDEO"
            channel != null -> "CHANNEL"
            else -> return null
        }
        val title = item.title?.trim()?.take(250)?.takeIf { it.isNotEmpty() } ?: return null
        return VideoCard(kind, video, playlist, channel, title, item.author?.take(250),
            safeAccountThumbnail(item.cardImageUrl), item.badgeText?.take(100), item.isLive, item.isShorts, item.isUpcoming)
    }
}

/** Optional enhanced projection must never make a valid legacy response fail. */
internal fun optionalSubscriptionSections(build: () -> SubscriptionSections): SubscriptionSections? =
    try { build() } catch (_: Exception) { null }
