package com.wallflow.screensaver

import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.util.Log
import androidx.preference.PreferenceManager
import ca.dstudio.atvlauncher.wallpaper.api.WallpaperBatch
import ca.dstudio.atvlauncher.wallpaper.api.WallpaperContract
import ca.dstudio.atvlauncher.wallpaper.api.WallpaperEnvironment
import ca.dstudio.atvlauncher.wallpaper.api.WallpaperItem
import ca.dstudio.atvlauncher.wallpaper.api.WallpaperProviderService
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.time.LocalDate
import java.util.concurrent.Executors

/**
 * ATV Launcher wallpaper plugin: hands the launcher a small daily batch of WallFlow wallpapers.
 *
 * - The pool is GET /wallpapers. Each new day the batch is topped up to BATCH_SIZE with wallpapers
 *   that were not yet shown in the current round; unseen ones carry over. A round ends when the
 *   pool has no unshown wallpapers left.
 * - Batch pictures are downloaded to filesDir/wallpapers and served by WallFlowWallpaperFiles
 *   (the launcher only takes https:// or content:// links, the server is plain http).
 * - A wallpaper counts as shown only after it stayed on screen for MIN_VIEW_MS while the launcher
 *   was attached; then it is reported with POST /wallpapers/<name>/seen.
 * - State (current batch, shown set, day) lives on this device only.
 */
class WallFlowWallpaperService : WallpaperProviderService() {

    private val executor = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())

    /** Main thread only. */
    private var pendingSeen: Runnable? = null

    private val state by lazy { getSharedPreferences(STATE_PREFS, MODE_PRIVATE) }

    override fun onAttach(env: WallpaperEnvironment) {
        cancelPendingSeen()
    }

    override fun onDetach() {
        cancelPendingSeen()
    }

    override fun onDestroy() {
        cancelPendingSeen()
        executor.shutdownNow()
        super.onDestroy()
    }

    override fun onRequest(reason: Int) {
        try {
            executor.execute {
                val batch = try {
                    buildBatch()
                } catch (e: Exception) {
                    Log.e(TAG, "Batch samenstellen mislukt: ${e.message}", e)
                    WallpaperBatch(emptyList(), NEXT_REQUEST_MS)
                }
                push(batch)
            }
        } catch (e: Exception) {
            push(WallpaperBatch(emptyList(), NEXT_REQUEST_MS))
        }
    }

    override fun onShown(itemId: String) {
        cancelPendingSeen()
        val task = Runnable {
            pendingSeen = null
            try {
                executor.execute { markSeen(itemId) }
            } catch (e: Exception) {
                Log.w(TAG, "markSeen niet gestart: ${e.message}")
            }
        }
        pendingSeen = task
        main.postDelayed(task, MIN_VIEW_MS)
    }

    override fun onFailed(itemId: String, why: Int) {
        Log.w(TAG, "Launcher kon '$itemId' niet gebruiken (reden $why)")
    }

    private fun cancelPendingSeen() {
        pendingSeen?.let { main.removeCallbacks(it) }
        pendingSeen = null
    }

    // ---- Batch ----------------------------------------------------------------------------

    /** Executor thread. Always returns a batch: an empty one means "nothing yet". */
    private fun buildBatch(): WallpaperBatch {
        val server = baseUrl()
        if (server == null) {
            Log.w(TAG, "Geen server ingesteld, lege batch")
            return WallpaperBatch(emptyList(), NEXT_REQUEST_MS)
        }

        val pool = fetchPool(server)
        val used = readList(KEY_USED).toMutableList()
        val batch = readList(KEY_BATCH).toMutableList()

        if (pool != null) {
            val poolSet = pool.toSet()
            used.retainAll(poolSet)
            batch.retainAll(poolSet)

            val today = LocalDate.now().toEpochDay()
            val newDay = today != state.getLong(KEY_DAY, -1L)
            if (newDay) batch.removeAll(used.toSet())

            if (newDay || batch.isEmpty()) {
                topUp(pool, used, batch)
                state.edit().putLong(KEY_DAY, today).apply()
            }
            writeList(KEY_USED, used)
            writeList(KEY_BATCH, batch)
        } else {
            Log.w(TAG, "Server niet bereikbaar, huidige batch blijft staan")
        }

        val dir = File(filesDir, WALLPAPER_DIR).apply { mkdirs() }
        val batchSet = batch.toSet()
        dir.listFiles()?.forEach { if (it.name !in batchSet) it.delete() }

        val ready = batch.filter { name ->
            if (pool == null) File(dir, name).isFile else download(server, dir, name)
        }

        val items = ready.map { name ->
            WallpaperItem(
                id = name,
                uri = "content://$packageName.wallpapers/${Uri.encode(name)}",
                mode = WallpaperContract.MODE_FILL,
            )
        }
        Log.i(TAG, "Batch: ${items.size} van ${batch.size} klaar (pool ${pool?.size ?: "?"}, gezien ${used.size})")
        return WallpaperBatch(items, NEXT_REQUEST_MS)
    }

    /** Fills [batch] up to BATCH_SIZE from [pool], starting a new round when the pool runs dry. */
    private fun topUp(pool: List<String>, used: MutableList<String>, batch: MutableList<String>) {
        val need = BATCH_SIZE - batch.size
        if (need <= 0) return

        val fresh = pool.filter { it !in used && it !in batch }.shuffled()
        if (fresh.size >= need) {
            batch.addAll(fresh.take(need))
            return
        }

        // Round complete: take what is left, then start a new round for the remainder.
        batch.addAll(fresh)
        used.clear()
        val more = pool.filter { it !in batch }.shuffled().take(need - fresh.size)
        batch.addAll(more)
    }

    // ---- Seen -----------------------------------------------------------------------------

    /** Executor thread. */
    private fun markSeen(name: String) {
        val used = readList(KEY_USED).toMutableList()
        if (name !in used) {
            used.add(name)
            writeList(KEY_USED, used)
        }
        val server = baseUrl() ?: return
        try {
            val connection = URL("$server/wallpapers/$name/seen").openConnection() as HttpURLConnection
            connection.requestMethod = "POST"
            connection.connectTimeout = 10_000
            connection.readTimeout = 10_000
            val code = connection.responseCode
            connection.disconnect()
            Log.i(TAG, "Gemeld als getoond: $name (status $code)")
            saveReport(code.toString())
        } catch (e: Exception) {
            Log.e(TAG, "Melden van 'getoond' voor '$name' mislukt: ${e.message}")
            saveReport(REPORT_FAILED)
        }
    }

    private fun saveReport(result: String) {
        state.edit()
            .putLong(KEY_REPORT_AT, System.currentTimeMillis())
            .putString(KEY_REPORT_RESULT, result)
            .apply()
    }

    // ---- Server ---------------------------------------------------------------------------

    private fun baseUrl(): String? {
        val address = PreferenceManager.getDefaultSharedPreferences(this)
            .getString(PREF_SERVER_URL, "")?.trim()?.trimEnd('/').orEmpty()
        if (address.isEmpty()) return null
        return if (address.startsWith("http://") || address.startsWith("https://")) address else "http://$address"
    }

    /** GET /wallpapers, or null when the server cannot be reached. */
    private fun fetchPool(server: String): List<String>? = try {
        val connection = URL("$server/wallpapers").openConnection() as HttpURLConnection
        connection.connectTimeout = 10_000
        connection.readTimeout = 10_000
        val body = connection.inputStream.bufferedReader().use { it.readText() }
        connection.disconnect()
        val array = JSONObject(body).getJSONArray("wallpapers")
        List(array.length()) { array.getString(it) }
    } catch (e: Exception) {
        Log.e(TAG, "Ophalen wallpaperlijst mislukt: ${e.message}")
        null
    }

    /** Downloads [name] into [dir] unless it is already there. True when the file is usable. */
    private fun download(server: String, dir: File, name: String): Boolean {
        val target = File(dir, name)
        if (target.isFile && target.length() > 0) return true

        val part = File(dir, "$name.part")
        return try {
            val connection = URL("$server/wallpapers/$name").openConnection() as HttpURLConnection
            connection.connectTimeout = 10_000
            connection.readTimeout = 30_000
            connection.inputStream.use { input -> part.outputStream().use { input.copyTo(it) } }
            connection.disconnect()
            part.length() > 0 && part.renameTo(target)
        } catch (e: Exception) {
            Log.e(TAG, "Downloaden van '$name' mislukt: ${e.message}")
            part.delete()
            false
        }
    }

    // ---- State ----------------------------------------------------------------------------

    private fun readList(key: String): List<String> =
        state.getString(key, "")?.split('\n')?.filter { it.isNotEmpty() }.orEmpty()

    private fun writeList(key: String, list: List<String>) {
        state.edit().putString(key, list.joinToString("\n")).apply()
    }

    companion object {
        const val TAG = "WallFlowWallpaper"
        const val PREF_SERVER_URL = "server_url"
        const val STATE_PREFS = "wallflow_wallpaper_plugin"
        const val KEY_USED = "used"
        const val KEY_BATCH = "batch"
        const val KEY_DAY = "day"
        const val KEY_REPORT_AT = "report_at"
        const val KEY_REPORT_RESULT = "report_result"
        const val REPORT_FAILED = "failed"
        const val WALLPAPER_DIR = "wallpapers"

        /** Wallpapers per day. */
        const val BATCH_SIZE = 15

        /** A wallpaper counts as shown after this long on screen. */
        const val MIN_VIEW_MS = 10_000L

        /** The batch only changes on a new day; the launcher may ask more often. */
        const val NEXT_REQUEST_MS = 3_600_000L
    }
}
