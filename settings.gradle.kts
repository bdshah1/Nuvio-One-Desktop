pluginManagement { repositories { gradlePluginPortal(); mavenCentral(); google() } }
dependencyResolutionManagement { repositories { mavenCentral(); google() } }
rootProject.name = "NuvioOneEngineTrial"
include(":engine-jvm")
include(":provider")
