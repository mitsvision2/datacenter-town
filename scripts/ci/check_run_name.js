// The new-run dialog's suggested name, checked without a browser.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const html = fs.readFileSync("environment/frontend_server/templates/dashboard/dashboard.html", "utf8");
const runNameFor = new Function(`${/function runNameFor\([\s\S]*?\n\}/.exec(html)[0]}; return runNameFor;`)();
const day = new Date(2026, 11, 4);
assert.equal(runNameFor("base_the_ville_datacenter_n8", [], "staging", day), "stg-datacenter_n8-dec04");
assert.equal(runNameFor("base_the_ville_datacenter_n8", ["stg-datacenter_n8-dec04"], "production", day), "prod-datacenter_n8-dec04");
assert.equal(runNameFor("stg-datacenter_n8-dec04", ["stg-datacenter_n8-dec04"], "staging", day), "stg-datacenter_n8-dec04-2");
assert.equal(runNameFor("stg-datacenter_n8-dec01-3", ["stg-datacenter_n8-dec04", "stg-datacenter_n8-dec04-2"], "staging", day), "stg-datacenter_n8-dec04-3");
assert.equal(runNameFor("mock-ui", [], "staging", day), "stg-mock-ui-dec04");
assert.equal(runNameFor("", [], undefined, day), "stg-run-dec04");
console.log("Run names OK");
