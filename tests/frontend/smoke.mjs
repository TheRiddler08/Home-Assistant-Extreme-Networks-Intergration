// Browser smoke test of the Network panel and cards against the harness.
//
//   npm install --no-save playwright && npx playwright install chromium
//   node tests/frontend/smoke.mjs
//
// Serves the repository, opens tests/frontend/harness.html, clicks through the
// panel and checks the actions sent, that nothing throws, and that the page
// never scrolls sideways on a phone.

import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { extname, join, normalize, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const { chromium } = require("playwright");

const root = resolve(fileURLToPath(new URL("../..", import.meta.url)));
const types = { ".html": "text/html", ".js": "text/javascript", ".json": "application/json" };
const server = createServer(async (req, res) => {
  const path = normalize(decodeURIComponent(new URL(req.url, "http://x").pathname)).replace(/^([/\\])+/, "");
  const file = join(root, path);
  if (!file.startsWith(root)) return res.writeHead(403).end();
  try {
    const body = await readFile(file);
    res.writeHead(200, { "Content-Type": types[extname(file)] || "application/octet-stream" }).end(body);
  } catch {
    res.writeHead(404).end();
  }
});
await new Promise((ok) => server.listen(0, "127.0.0.1", ok));
const base = `http://127.0.0.1:${server.address().port}/tests/frontend/harness.html`;

const failures = [];
process.on("exit", () => failures.length && console.error("collected:", failures.slice(0, 5)));
const check = (cond, message) => {
  if (!cond) failures.push(message);
};

const browser = await chromium.launch();
async function open(query, viewport = { width: 1280, height: 900 }) {
  const page = await browser.newPage({ viewport });
  page.on("pageerror", (err) => failures.push(`${query}: ${err.message}`));
  page.on("console", (msg) => msg.type() === "error" && failures.push(`${query}: console error ${msg.text()}`));
  await page.goto(base + query);
  await page.waitForFunction(() => window.harnessReady);
  await page.waitForTimeout(300);
  return page;
}

// Overview: one tile per device, problems counted.
let page = await open("?view=panel");
const panel = () => page.locator("aerohive-network-panel");
check((await panel().locator(".tile").count()) === 6, "overview shows 6 device tiles");
check((await panel().locator(".summary .bad .big").textContent()).trim() === "4", "overview counts 4 problems");
await panel().locator(".tile").first().click();
await page.waitForTimeout(200);
check((await panel().locator(".faceplate .port").count()) === 52, "switch faceplate has 52 ports");
check((await panel().locator('.faceplate [data-port="21"] .b-dev.k-ap').count()) === 1, "the access point plugged into port 21 shows on it");
check((await panel().locator('.faceplate [data-port="21"]').getAttribute("title")).includes("Access point: ap-upstairs"), "port 21's title names the access point");

// Port dialog: PoE off, rename, uplink needs confirmation, reboot asks about unsaved changes.
await panel().locator('.faceplate [data-port="4"]').click();
await panel().locator('[data-toggle="poe"]').evaluate((el) => el.click());
await page.waitForTimeout(1000);
await panel().locator("#port-name").fill("cam-drive");
await panel().locator('[data-action="rename"]').click();
await page.waitForTimeout(1000);
check((await panel().locator('.faceplate [data-port="4"]').getAttribute("title")).includes("cam-drive"), "rename shows on the faceplate");
await panel().locator('[data-action="close"]').first().click();
await panel().locator('.faceplate [data-port="49"]').click();
await panel().locator('[data-toggle="port"]').evaluate((el) => el.click());
check((await panel().locator('[role="alertdialog"]').count()) === 1, "turning off an uplink asks first");
await panel().locator('[data-action="close"]').first().click(); // cancel -> back to the port
check((await panel().locator('[data-toggle="port"]').isChecked()) === true, "cancelled uplink stays on");
await panel().locator('[data-action="close"]').first().click();
await panel().locator('.detail-head [data-action="reboot"]').click();
check((await panel().locator('input[data-choice="save"]').count()) === 2, "reboot offers save / discard with unsaved changes");
await panel().locator('input[data-choice="save"][value="discard"]').check();
await panel().locator('[data-action="reboot-confirm"]').click();
await page.waitForTimeout(800);
const calls = await page.evaluate(() => window.serviceCalls.map((c) => [c.service, c.data]).filter((c) => c[0] !== "plan/get")); // the port dialog reads the setup (network choice)
check(JSON.stringify(calls.map((c) => c[0])) === JSON.stringify(["set_poe", "set_port_description", "reboot"]), `actions sent: ${JSON.stringify(calls)}`);
check(calls[2] && calls[2][1].save_changes === false && calls[2][1].confirm === true, "reboot without saving sends save_changes: false");
await page.close();

// Port speed: set port 3 to 100 Mbit/s half duplex; an uplink asks first.
page = await open("?view=panel&path=X450e-48p");
await panel().locator('.faceplate [data-port="9"]').click();
check((await panel().locator("#port-speed").inputValue()) === "100", "the configured speed is shown");
await panel().locator('[data-action="close"]').first().click();
await panel().locator('.faceplate [data-port="3"]').click();
check(await panel().locator('[data-action="port-speed"]').isDisabled(), "Apply waits for a change");
await panel().locator("#port-speed").selectOption("100");
await panel().locator("#port-duplex").selectOption("half");
await panel().locator('[data-action="port-speed"]').click();
await page.waitForTimeout(900);
await panel().locator('[data-action="close"]').first().click();
await panel().locator('.faceplate [data-port="49"]').click();
await panel().locator("#port-speed").selectOption("1000");
check(await panel().locator("#port-duplex").isDisabled(), "1 Gbit/s is full duplex only");
await panel().locator('[data-action="port-speed"]').click();
check((await panel().locator('[role="alertdialog"]').count()) === 1, "changing an uplink's speed asks first");
await panel().locator('[data-action="confirm-yes"]').click();
await page.waitForTimeout(900);
const speedCalls = await page.evaluate(() => window.serviceCalls.filter((c) => c.service === "set_port_speed").map((c) => c.data));
check(speedCalls.length === 2 && speedCalls[0].port === "3" && speedCalls[0].speed === "100" && speedCalls[0].duplex === "half" && !speedCalls[0].force
  && speedCalls[1].port === "49" && speedCalls[1].speed === "1000" && speedCalls[1].force === true, `port speed calls: ${JSON.stringify(speedCalls)}`);
await page.close();

// OPNsense router: gateways and networks, no Save/Back up, LAN devices listed.
page = await open("?view=panel&path=opnsense");
const opnText = (await panel().locator(".content").textContent()) || "";
check(opnText.includes("Internet gateways") && opnText.includes("STARLINK_DHCP") && opnText.includes("igc1.30"), "OPNsense page shows gateways and networks");
check((await panel().locator('.detail-head [data-action="save"], .detail-head [data-action="backup"]').count()) === 0, "OPNsense has no Save or Back up buttons");
await page.close();

// Restore flow on the SR switch.
page = await open("?view=panel&path=SR2208P");
await panel().locator('.banner [data-action="restore"]').click();
await panel().locator('[data-action="restore-confirm"]').click();
await page.waitForTimeout(1000);
check((await panel().locator(".banner.err").count()) === 0, "restoring clears the changed-after-reboot banner");
await page.close();

// Wi-Fi tab: timer, edit, add, toggle; non-admins can only look.
page = await open("?view=panel&path=wifi");
check((await panel().locator(".net").count()) === 4, "Wi-Fi tab lists 4 networks");
check((await panel().locator('.net[data-ssid="Unknown"] [data-action="wifi-edit"], .net[data-ssid="Unknown"] [data-action="wifi-timer"]').count()) === 0, "an unconfigured entry has no edit/timer");
check(await panel().locator('.net[data-ssid="Unknown"] [data-wifi-toggle]').isDisabled(), "an unconfigured entry can't be switched");
check((await panel().locator(".muted").first().textContent()).includes("2 access points"), "router with Wi-Fi counts as an access point");
await panel().locator('.net[data-ssid="Guest Wifi"] [data-action="wifi-timer"]').click();
await panel().locator('input[data-field="minutes"][value="120"]').check();
await panel().locator('[data-action="wifi-timer-start"]').click();
await page.waitForTimeout(900);
check((await panel().locator('.net[data-ssid="Guest Wifi"] .timer-note').count()) === 1, "timer shows on the network");
check(!(await panel().locator('.net[data-ssid="Guest Wifi"] [data-wifi-toggle]').isChecked()), "network is off during the timer");
await panel().locator('.net[data-ssid="AP460C"] [data-action="wifi-edit"]').click();
await panel().locator('input[data-field="bands"][value="5 GHz"]').uncheck();
await panel().locator("#wifi-password").fill("short");
await panel().locator('[data-action="wifi-save"]').click();
check((await panel().locator(".toast.err").count()) === 1, "short Wi-Fi password is refused before sending");
await panel().locator("#wifi-password").fill("long-enough-key");
await panel().locator('[data-action="wifi-save"]').click();
await page.waitForTimeout(900);
await panel().locator('[data-action="wifi-add"]').first().click();
await panel().locator("#wifi-name").fill("Kids");
await panel().locator('[data-action="wifi-create"]').click();
await page.waitForTimeout(900);
check((await panel().locator(".net").count()) === 5, "new network appears");
await panel().locator('.net[data-ssid="IoT"] [data-wifi-toggle]').evaluate((el) => el.click());
await page.waitForTimeout(900);
check(((await panel().locator(".toast").textContent()) || "").includes("IoT turned off"), "Wi-Fi toggle confirms with a message");
const wifiCalls = await page.evaluate(() => window.serviceCalls.map((c) => c.data));
check(JSON.stringify(wifiCalls) === JSON.stringify([
  { type: "aerohive_local/wifi/update", ssid: "Guest Wifi", enabled: false, duration_minutes: 120 },
  { type: "aerohive_local/wifi/update", ssid: "AP460C", password: "long-enough-key", bands: ["2.4 GHz"] },
  { type: "aerohive_local/wifi/create", ssid: "Kids", bands: ["2.4 GHz", "5 GHz"], hidden: false },
  { type: "aerohive_local/wifi/update", ssid: "IoT", enabled: false },
]), `Wi-Fi commands sent: ${JSON.stringify(wifiCalls)}`);
await page.close();
page = await open("?view=panel&path=wifi&admin=0");
check((await panel().locator('[data-action="wifi-edit"], [data-action="wifi-add"]').count()) === 0, "non-admins get no Wi-Fi controls");
check(await panel().locator(".net [data-wifi-toggle]").first().isDisabled(), "non-admin toggles are disabled");
await page.close();

// Setup tab: template, add a network and Wi-Fi, access matrix, save, add a timed key, review and apply.
page = await open("?view=panel&path=setup");
await panel().locator('[data-action="plan-template"]').click();
await page.waitForTimeout(500);
check((await panel().locator('[data-action="plan-net-edit"]').count()) === 3, "template adds its networks");
await panel().locator('[data-action="plan-net-add"]').click();
await panel().locator("#net-name").fill("Guest Wi-Fi");
await panel().locator("#net-vlan").fill("30");
await panel().locator("#net-subnet").fill("10.99.99.1/24");
await panel().locator('[data-action="plan-net-done"]').click();
check((await panel().locator(".toast.err").textContent()).includes("VLAN 30 is already used"), "duplicate VLAN is refused");
await panel().locator("#net-vlan").fill("40");
await panel().locator('[data-action="plan-net-done"]').click();
await panel().locator('input[data-plan="reach"][data-from="iso"][data-to="iot"]').check();
await panel().locator('[data-action="plan-wifi-add"]').click();
await panel().locator("#pw-ssid").fill("Guest");
await panel().locator("#pw-network").selectOption("guest_wi_fi");
await panel().locator("#plan-password").fill("guest-pass-1");
await panel().locator('[data-action="plan-wifi-done"]').click();
await panel().locator('input[data-plan="switch_trunk"]').first().fill("47-48");
await panel().locator('[data-action="plan-save"]').click(); // the field's change (on blur) must not swallow this click
await page.waitForTimeout(700);
await panel().locator('[data-action="plan-key-add"]').click();
await panel().locator("#key-name").fill("Living room TV");
await panel().locator('input[data-field="minutes"][value="15"]').check();
await panel().locator('[data-action="plan-key-create"]').click();
await page.waitForTimeout(1000);
check(((await panel().locator(".key-box").textContent()) || "").trim() === "Kx7mPq2vR9tw", "the new key is shown");
await panel().locator('.dialog [data-action="close"]').last().click();
await panel().locator('[data-action="plan-review"]').click();
await page.waitForTimeout(900);
check((await panel().locator(".apply-row").count()) === 5, "review lists both switches and the access points");
await panel().locator('[data-action="plan-apply"]').click();
await page.waitForTimeout(900);
check((await panel().locator(".chip.ok").count()) === 5, "every device reports done");
await panel().locator('.dialog [data-action="close"]').last().click();
// Key dialog has a QR code; Wi-Fi with a password has a QR button.
await panel().locator('[data-action="plan-key-show"]').first().click();
await page.waitForTimeout(500);
check((await panel().locator(".qr-box svg").count()) === 1, "key dialog shows a QR code");
await panel().locator('.dialog [data-action="close"]').last().click();
await panel().locator('[data-action="plan-wifi-qr"][data-wifi="guest"]').click();
await page.waitForTimeout(500);
check(((await panel().locator(".key-box").textContent()) || "").trim() === "guest-pass-1" && (await panel().locator(".qr-box svg").count()) === 1, "Wi-Fi QR shows its password and code");
await panel().locator('.dialog [data-action="close"]').last().click();
// Key rotation: a permanent key changed every 6 months; start a new key now, then "Device updated".
await panel().locator('[data-action="plan-key-add"]').click();
await panel().locator("#key-name").fill("Nest speaker");
await panel().locator("#key-rotate").selectOption("182");
await panel().locator('[data-action="plan-key-create"]').click();
await page.waitForTimeout(900);
await panel().locator('.dialog [data-action="close"]').last().click();
check(((await panel().locator(".content").textContent()) || "").includes("changes every 6 months"), "the schedule shows on the key");
await panel().locator('[data-action="plan-key-rotate"]').first().click();
await panel().locator("#rot-cutoff").selectOption("14");
await panel().locator('[data-action="plan-key-rotate-start"]').click();
await page.waitForTimeout(900);
check(((await panel().locator(".key-box").textContent()) || "").trim() === "Nw3wKeyAbc12", "the new key is shown after starting a rotation");
await panel().locator('.dialog [data-action="close"]').last().click();
check((await panel().locator('[data-action="plan-key-rotate-finish"]').count()) === 1, "a rotating key offers Device updated");
await panel().locator('[data-action="plan-key-rotate-finish"]').click();
await panel().locator('[data-action="confirm-yes"]').click();
await page.waitForTimeout(700);
check((await panel().locator('[data-action="plan-key-rotate-finish"]').count()) === 0, "finishing the rotation clears it");
check((await panel().locator('input[data-plan="switch_trunk"]').count()) === 2, "both switches (ExtremeXOS and SR) get trunk ports");
// Rules: TVs go to homeISO in the IoT network, automatically.
await panel().locator('[data-action="plan-rules-edit"]').click();
await panel().locator('[data-action="plan-rule-add"]').click();
await panel().locator('select[data-rule="0"][data-rule-field="kind"]').selectOption("tv_or_streaming");
await panel().locator('select[data-rule="0"][data-rule-field="network"]').selectOption("iot");
await panel().locator('input[data-rule="0"][data-rule-field="auto"]').evaluate((el) => el.click());
await panel().locator('[data-action="plan-rules-done"]').click();
await panel().locator("#ob-hour").fill("5");
await panel().locator("#ob-hour").dispatchEvent("change");
// Onboarding: turn the portal on, approve the waiting device.
await panel().locator('input[data-plan="ob_enabled"]').evaluate((el) => el.click());
await panel().locator("#ob-wifi").selectOption("guest");
await panel().locator('[data-action="plan-save"]').click();
await page.waitForTimeout(700);
await panel().locator('[data-action="plan-ob-approve"]').click();
check((await panel().locator("#ap-net").inputValue()) === "iot", "approve starts with the rule's network");
await panel().locator('[data-action="plan-ob-approve-confirm"]').click();
await page.waitForTimeout(800);
check(((await panel().locator(".toast").textContent()) || "").includes("Living room TV approved"), "approving confirms with a message");
check((await panel().locator('[data-action="plan-ob-approve"]').count()) === 0, "no device left waiting");
// Customise the portal: texts, colour, kinds, own page, live preview.
await panel().locator('[data-action="plan-portal-edit"]').click();
await page.waitForTimeout(600);
check(((await panel().locator("iframe.portal-preview").getAttribute("srcdoc")) || "").includes("<h1>Welcome</h1>"), "portal preview shows the current page");
await panel().locator("#pt-title").fill("Acme guest access");
await panel().locator("#pt-button").fill("Let me in");
await panel().locator("#pt-kinds").fill("Laptop\nConsole");
await panel().locator('input[data-field="color_accent"]').evaluate((el) => { el.value = "#ff6600"; el.dispatchEvent(new Event("input", { bubbles: true })); el.dispatchEvent(new Event("change", { bubbles: true })); });
await page.waitForTimeout(700);
const srcdoc = (await panel().locator("iframe.portal-preview").getAttribute("srcdoc")) || "";
check(srcdoc.includes("Acme guest access") && srcdoc.includes("Let me in") && srcdoc.includes("#ff6600"), "preview follows the edits");
await panel().locator('input[data-field="use_custom"]').evaluate((el) => el.click());
await panel().locator('[data-action="plan-portal-default"]').click();
await page.waitForTimeout(600);
check(((await panel().locator("#pt-html").inputValue()) || "").includes("{{content}}"), "own page starts from the standard page");
await panel().locator("#pt-html").fill("<html><body><p>no marker</p></body></html>");
await panel().locator('[data-action="plan-portal-done"]').click();
check(((await panel().locator(".toast.err").textContent()) || "").includes("{{content}}"), "own page without {{content}} is refused");
await panel().locator("#pt-html").fill("<html><body><div class=brand>ACME</div>{{content}}</body></html>");
await panel().locator('[data-action="plan-portal-page"][data-page="approved"]').click();
await page.waitForTimeout(600);
check(((await panel().locator("iframe.portal-preview").getAttribute("srcdoc")) || "").includes("<div class=brand>ACME</div><h1>Acme guest access</h1>"), "preview uses the own page");
await panel().locator('[data-action="plan-portal-done"]').click();
await panel().locator('[data-action="plan-save"]').click();
await page.waitForTimeout(700);
const planCalls = await page.evaluate(() => window.serviceCalls.map((c) => c.data));
const looked = planCalls.filter((c) => c.type === "aerohive_local/plan/save").pop().plan.onboarding;
check(looked.title === "Acme guest access" && looked.button === "Let me in" && looked.colors.accent === "#ff6600" && JSON.stringify(looked.kinds) === '["Laptop","Console"]' && looked.use_custom === true && looked.custom_html.includes("{{content}}"), `portal look saved: ${JSON.stringify(looked).slice(0, 300)}`);
const approve = planCalls.find((c) => c.type === "aerohive_local/plan/onboard_approve");
check(approve && approve.request_id === "021122334455" && approve.wifi === "homeiso" && approve.network === "iot" && approve.bind_mac === false, `approve request: ${JSON.stringify(approve)}`);
const scheduled = planCalls.find((c) => c.type === "aerohive_local/plan/key_add" && c.name === "Nest speaker");
check(scheduled && scheduled.rotate_days === 182 && scheduled.cutoff_days === undefined, `scheduled key: ${JSON.stringify(scheduled)}`);
const rot = planCalls.find((c) => c.type === "aerohive_local/plan/key_rotate");
check(rot && rot.cutoff_days === 14 && rot.key_ids.length === 1, `rotate request: ${JSON.stringify(rot)}`);
const ruleSave = planCalls.filter((c) => c.type === "aerohive_local/plan/save").pop().plan.onboarding;
check(JSON.stringify(ruleSave.rules) === JSON.stringify([{ kind: "tv_or_streaming", wifi: "homeiso", network: "iot", minutes: null, auto: true }]) && ruleSave.max_per_hour === 5, `rules saved: ${JSON.stringify(ruleSave.rules)} ${ruleSave.max_per_hour}`);
const obSave = planCalls.filter((c) => c.type === "aerohive_local/plan/save").pop();
check(obSave && obSave.plan.onboarding.enabled === true && obSave.plan.onboarding.wifi === "guest", "onboarding settings are saved");
const saved = planCalls.filter((c) => c.type === "aerohive_local/plan/save")[0];
check(saved && saved.secrets["wifi:guest"] === "guest-pass-1", "the Wi-Fi password is sent with the save");
check(saved && saved.plan.networks.find((n) => n.id === "iso").reach.includes("iot"), "the access matrix is saved");
check(saved && saved.plan.devices.switch_trunks && Object.values(saved.plan.devices.switch_trunks).includes("47-48"), "switch trunk ports are saved");
const keyCall = planCalls.find((c) => c.type === "aerohive_local/plan/key_add");
check(keyCall && keyCall.minutes === 15 && keyCall.wifi === "homeiso", `key request: ${JSON.stringify(keyCall)}`);
await page.close();

// OPNsense as the Setup router: its trunk hint and the API changes in the review.
page = await open("?view=panel&path=setup");
await panel().locator('[data-action="plan-template"]').click();
await page.waitForTimeout(400);
await panel().locator("#plan-router").selectOption("opnsense");
await page.waitForTimeout(400);
check(((await panel().locator("#plan-trunks").locator("xpath=../..").textContent()) || "").includes("LAN port"), "OPNsense trunk hint");
await panel().locator('[data-action="plan-save"]').click();
await page.waitForTimeout(500);
await panel().locator('[data-action="plan-review"]').click();
await page.waitForTimeout(700);
const review = (await panel().locator(".dialog").last().textContent()) || "";
check(review.includes("vlan0.") && review.includes("no undo through its API"), "OPNsense review shows the API changes");
await page.screenshot({ path: process.env.SHOT_DIR ? `${process.env.SHOT_DIR}/opnsense-review.png` : "/dev/null" }).catch(() => {});
await panel().locator('.dialog [data-action="close"]').last().click();

// Router extras: a port forward in Setup, then a fixed IP and a pause from a client's dialog.
await panel().locator('[data-action="plan-fwd-add"]').click();
await panel().locator("#fwd-name").fill("Web server");
await panel().locator("#fwd-port").fill("443");
await panel().locator("#fwd-ip").fill("192.168.9.41");
await panel().locator('[data-action="plan-fwd-save"]').click();
await page.waitForTimeout(700);
check(((await panel().locator(".content").textContent()) || "").includes("192.168.9.41:443"), "the port forward is listed");
await panel().locator('[data-action="tab"][data-tab="clients"]').click();
await page.waitForTimeout(200);
await panel().locator('#client-results tr[data-client-mac="02:00:00:04:00:3c"]').click();
await page.waitForTimeout(200);
await panel().locator("#client-fixed").fill("192.168.9.41");
await panel().locator('[data-action="client-fix"]').click();
await page.waitForTimeout(800);
await panel().locator('[data-action="client-block"][data-minutes="60"]').click();
await page.waitForTimeout(800);
const extrasText = (await panel().locator(".dialog").textContent()) || "";
check(extrasText.includes("Fixed IP") && extrasText.includes("Paused until") && extrasText.includes("End the pause"), "the client dialog shows the fixed IP and the pause");
await page.screenshot({ path: process.env.SHOT_DIR ? `${process.env.SHOT_DIR}/client-extras.png` : "/dev/null" }).catch(() => {});
await panel().locator('.dialog [data-action="close"]').last().click();
check(((await panel().locator('#client-results tr[data-client-mac="02:00:00:04:00:3c"]').textContent()) || "").includes("Paused until"), "the client list shows the pause");
const extraCalls = await page.evaluate(() => window.serviceCalls.filter((c) => ["plan/fixed_ip", "plan/block", "plan/forwards"].includes(c.service)).map((c) => c.data));
const byType = (t) => extraCalls.find((c) => c.type === `aerohive_local/${t}`) || {};
check(extraCalls.length === 3 && byType("plan/block").minutes === 60 && byType("plan/fixed_ip").ip === "192.168.9.41" && byType("plan/forwards").forwards[0].port === "443", `extras calls: ${JSON.stringify(extraCalls)}`);

// Power protection: choose the UPS sensors and the OPNsense router, then save.
await panel().locator('[data-action="tab"][data-tab="setup"]').click();
await page.waitForTimeout(300);
await panel().locator('[data-action="plan-power-edit"]').click();
await page.waitForTimeout(200);
await panel().locator('.dialog label.toggle:has(input[data-field="enabled"])').click();
await panel().locator("#pw-charge_entity").selectOption("sensor.w150_battery_charge");
await panel().locator("#pw-status_entity").selectOption("sensor.w150_status_data");
await panel().locator('.dialog input[data-field="devices"][value="opnsense"]').check();
await panel().locator('.dialog label.toggle:has(input[data-field="ha_host"])').click();
await panel().locator('[data-action="plan-power-save"]').click();
await page.waitForTimeout(800);
const powerCard = (await panel().locator(".content").textContent()) || "";
check(powerCard.includes("On battery") && powerCard.includes("87%") && powerCard.includes("shut down opnsense, then shut down Home Assistant"), "the power protection card shows the UPS and the plan");
const powerCall = (await page.evaluate(() => window.serviceCalls.filter((c) => c.service === "plan/power").map((c) => c.data)))[0] || {};
check(powerCall.power && powerCall.power.charge_entity === "sensor.w150_battery_charge" && powerCall.power.devices[0] === "opnsense" && powerCall.power.ha_host === true, `power call: ${JSON.stringify(powerCall)}`);
await page.screenshot({ path: process.env.SHOT_DIR ? `${process.env.SHOT_DIR}/power-card.png` : "/dev/null" }).catch(() => {});
await page.close();
page = await open("?view=panel&path=setup&admin=0");
check(((await panel().locator(".content").textContent()) || "").includes("Only administrators"), "non-admins can't see the setup");
await page.close();

// Clients search, cards, phone width.
page = await open("?view=panel&path=clients");
await panel().locator("#client-search").fill("pixel");
await page.waitForTimeout(100);
check((await panel().locator("#client-results tr").count()) === 2, "client search finds 2 Pixels");
await panel().locator("#client-search").fill("hikvision");
await page.waitForTimeout(100);
check((await panel().locator("#client-results tr").count()) === 2, "client search finds devices by maker");
await panel().locator("#client-search").fill("");
await panel().locator('#client-results tr[data-client-mac="02:00:00:04:00:3c"]').click();
await page.waitForTimeout(200);
const clientText = (await panel().locator(".dialog").textContent()) || "";
check(clientText.includes("Driveway camera") && clientText.includes("Hangzhou Hikvision") && clientText.includes("192.168.9.41") && clientText.includes("port 4") && clientText.includes("Outside"), "client dialog shows name, maker, IP, port and Home Assistant device");
await panel().locator("#client-nick").fill("Gate camera");
await panel().locator('[data-action="client-rename"]').click();
await page.waitForTimeout(800);
check(((await panel().locator(".dialog h2").textContent()) || "").includes("Gate camera"), "a nickname replaces the name");
await panel().locator('[data-action="client-port"]').click();
await page.waitForTimeout(300);
check((await panel().locator(".dialog h2").textContent()).startsWith("Port 4"), "the client dialog opens its port");
check(((await panel().locator(".client-list").textContent()) || "").includes("Gate camera"), "the port lists the device by name");
await panel().locator('.client-list [data-action="client-open"]').first().click();
check(((await panel().locator(".dialog h2").textContent()) || "").includes("Gate camera"), "a device on the port opens its details");
const renames = await page.evaluate(() => window.serviceCalls.filter((c) => c.service === "client/rename").map((c) => c.data));
check(renames.length === 1 && renames[0].mac === "02:00:00:04:00:3c" && renames[0].name === "Gate camera", `rename: ${JSON.stringify(renames)}`);
await page.close();
page = await open("?view=cards");
check((await page.locator("aerohive-switch-card").first().locator(".port").count()) === 52, "switch card renders the faceplate");
await page.close();
for (const query of ["?view=panel", "?view=panel&path=X450e-48p", "?view=panel&path=wifi", "?view=panel&path=setup", "?view=cards"]) {
  page = await open(query, { width: 360, height: 780 });
  check(!(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)), `${query}: no sideways scroll at 360 px`);
  await page.close();
}

await browser.close();
server.close();
if (failures.length) {
  console.error(`FAILED (${failures.length}):\n- ${failures.join("\n- ")}`);
  process.exit(1);
}
console.log("frontend smoke test passed");
