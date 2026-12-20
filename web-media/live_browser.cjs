// Optional browser probe. This is run only by live_probe.py on loopback.
const { chromium, firefox } = require(process.env.PW_CORE);
const origin = "http://127.0.0.1:" + process.argv[2] + "/";
const hold = Number(process.argv[3]);
const seekCount = Number(process.argv[4]);
const renew = process.argv[5] === "1";
const browsers = process.argv[6].split(",");
const recover = process.argv[7] === "1";
const explicitTargets = process.argv[8] ? process.argv[8].split(",").map(Number) : [];

async function test(name, browserType, options) {
  let browser;
  let page;
  let stage = "launch";
  let initial, heldPosition, completedSeeks = 0;
  let seekResumes = 0, seekRenewals = 0;
  try {
    browser = await browserType.launch({ headless: true, ...options });
    page = await browser.newPage({ viewport: { width: 1280, height: 720 } });
    stage = "startup";
    const started = Date.now();
    await page.goto(origin);
    await page.waitForFunction(() => {
      const video = document.querySelector("video");
      if (stats.fatal.length) throw Error("fatal playback");
      return video.currentTime > 2 && video.videoWidth > 0 && stats.audioTracks > 0;
    }, undefined, { timeout: 65000 });
    initial = await page.evaluate(() => {
      const video = document.querySelector("video");
      return {
        width: video.videoWidth, height: video.videoHeight, duration: video.duration,
        audioTracks: stats.audioTracks, levels: stats.levels, levelHeight: stats.levelHeight,
      };
    });
    initial.startupMs = Date.now() - started;
    stage = "hold";
    await page.waitForFunction(seconds => {
      if (stats.fatal.length) throw Error("fatal playback");
      return document.querySelector("video").currentTime > seconds;
    }, hold, { timeout: (hold + 20) * 1000 });
    heldPosition = await page.evaluate(() => document.querySelector("video").currentTime);
    for (let index = 0; index < seekCount; index++) {
      stage = "seek " + (index + 1);
      const target = explicitTargets.length > index ? explicitTargets[index] : index % 2 === 0
        ? Math.min(initial.duration - 10, Math.max(152, hold + 32) + index * 3)
        : 6 + index;
      await page.evaluate(seconds => {
        window.seekResumeAttempted = false;
        document.querySelector("video").currentTime = seconds;
      }, target);
      const waitForSeek = timeout => page.waitForFunction(({seconds, recover}) => {
        const video = document.querySelector("video");
        if (recover && !window.seekResumeAttempted && video.paused && !video.seeking && video.readyState >= 3) {
          window.seekResumeAttempted = true;
          video.play().catch(() => {});
        }
        return !video.seeking && video.readyState >= 2 && video.currentTime > seconds + 0.5
          && video.currentTime < seconds + 15;
      }, {seconds:target,recover}, {timeout});
      try {
        await waitForSeek(recover ? 12000 : 25000);
      } catch (error) {
        if (!recover || seekRenewals >= 3 || error.name !== "TimeoutError") throw error;
        await page.evaluate(() => window.renew());
        seekRenewals++;
        await waitForSeek(65000);
      }
      if (await page.evaluate(() => window.seekResumeAttempted)) seekResumes++;
      completedSeeks++;
    }
    let renewalRestored = null;
    if (renew) {
      stage = "renew";
      const before = await page.evaluate(() => document.querySelector("video").currentTime);
      await page.evaluate(() => window.renew());
      await page.waitForFunction(position => {
        const video = document.querySelector("video");
        return !video.seeking && video.readyState >= 2
          && video.currentTime > position + 0.5 && video.currentTime < position + 15;
      }, before, { timeout: 65000 });
      renewalRestored = true;
    }
    const final = await page.evaluate(() => ({ fatalCount: stats.fatal.length, levelHeight: stats.levelHeight }));
    const passed = final.fatalCount === 0;
    console.log(JSON.stringify({ browser: name, initial, heldPosition, completedSeeks, seekResumes, seekRenewals, renewalRestored, ...final, passed }));
    return passed;
  } catch (error) {
    const observed = page ? await page.evaluate(() => {
      const video = document.querySelector("video");
      return {
        position:video?.currentTime, paused:video?.paused, seeking:video?.seeking,
        readyState:video?.readyState,
        fatal:window.stats?.fatal ?? [], recoverable:window.stats?.recoverable ?? [],
      };
    }).catch(() => null) : null;
    // Report only fixed classifications. Never print a received media URL.
    const classify = values => (values ?? []).filter(value => /^(resolver status \d{3}|[a-zA-Z]+Error:[a-zA-Z]+)$/.test(value));
    if (observed) {
      observed.fatal = classify(observed.fatal);
      observed.recoverable = classify(observed.recoverable);
    }
    console.log(JSON.stringify({
      browser: name, stage, passed: false, errorType: error.name,
      initial, heldPosition, completedSeeks, seekResumes, seekRenewals, observed,
    }));
    return false;
  } finally {
    if (browser) await browser.close();
  }
}

(async () => {
  const results = await Promise.all(browsers.map(name => {
    if (name === "Edge") return test("Edge", chromium, {channel: "msedge"});
    if (name === "Firefox") return new Promise(resolve => setTimeout(resolve, browsers.length > 1 ? 5000 : 0))
      .then(() => test("Firefox", firefox, {}));
    return false;
  }));
  process.exitCode = results.every(Boolean) ? 0 : 1;
})().catch(() => { process.exitCode = 1; });
