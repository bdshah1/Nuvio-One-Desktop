package home.nuvio.onetube

import java.util.UUID

internal data class SearchScope(val query: String, val filter: SearchFilter, val shelf: Int)
/** Serialize response timeout with the commit of a search continuation. */
internal class SearchCompletion {
    private var timedOut = false
    private var result: Page? = null
    @Synchronized fun finish(commit: () -> Page): Page {
        if (timedOut) throw EngineException(503)
        return commit().also { result = it }
    }
    @Synchronized fun timeoutOrResult(): Page? {
        result?.let { return it }
        timedOut = true
        return null
    }
}
internal class PageCursors<T> {
    private data class Entry<T>(val owner: String, val value: T, val expires: Long, val search: SearchScope?)
    private val entries = LinkedHashMap<String, Entry<T>>()

    fun put(owner: String, value: T, now: Long, scope: SearchScope? = null): String {
        entries.entries.removeIf { it.value.expires <= now }
        while (entries.values.count { it.owner == owner } >= 24) entries.remove(entries.entries.first { it.value.owner == owner }.key)
        while (entries.size >= 256) entries.remove(entries.keys.first())
        return UUID.randomUUID().toString().also { entries[it] = Entry(owner, value, now + 300_000, scope) }
    }
    fun get(token: String, owner: String, scope: SearchScope?, now: Long): T? =
        entries[token]?.takeIf { it.owner == owner && it.search == scope && it.expires > now }?.value
    fun remove(token: String) { entries.remove(token) }
}
