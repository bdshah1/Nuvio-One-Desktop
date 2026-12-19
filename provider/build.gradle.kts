plugins {
    kotlin("jvm")
    application
}

dependencies {
    implementation(project(":engine-jvm"))
    testImplementation(kotlin("test"))
    testImplementation("org.junit.jupiter:junit-jupiter:5.11.4")
    testRuntimeOnly("org.junit.platform:junit-platform-launcher")
}

kotlin { jvmToolchain(21) }
application { mainClass.set("home.nuvio.onetube.ServerKt") }
tasks.test { useJUnitPlatform() }
