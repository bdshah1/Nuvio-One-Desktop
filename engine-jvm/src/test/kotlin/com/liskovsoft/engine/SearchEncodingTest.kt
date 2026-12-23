package com.liskovsoft.engine

import com.google.gson.JsonParser
import com.liskovsoft.youtubeapi.search.SearchApiHelper
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse

class SearchEncodingTest {
    @Test fun queryIsAJsonStringForAllFilters() {
        val query = "quotes \" slash \\ apostrophe ' snow 雪\nline"
        for (params in listOf(null, "EgIQCQ%3D%3D", "EgIQAQ%3D%3D")) {
            val json = JsonParser.parseString("{" + SearchApiHelper.searchFields(query, params) + "}").asJsonObject
            assertEquals(query, json["query"].asString)
            if (params == null) assertFalse(json.has("params")) else assertEquals(params, json["params"].asString)
        }
    }
}
