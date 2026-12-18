"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const fs = require("node:fs");
const vm = require("node:vm");
const html = fs.readFileSync("index.html", "utf8");
const start = html.indexOf("async function readOnlyFetch(");
const end = html.indexOf("function catalogFetch(", start);
assert.ok(start >= 0 && end > start);
const source = html.slice(start, end);

function harness(statuses, retryAfter="1") {
  let calls=0, cancels=0;
  const waits=[];
  const ctx=vm.createContext({
    URL, DOMException, location:{href:"https://example.invalid/"},
    Math:{random:()=>0, min:Math.min},
    setTimeout(fn, ms){waits.push(ms); queueMicrotask(fn); return 1;},
    clearTimeout(){},
    async fetch(){
      const status=statuses[Math.min(calls++, statuses.length-1)];
      return {status, headers:{get:()=>retryAfter}, body:{async cancel(){cancels++;}}};
    }
  });
  vm.runInContext(source,ctx);
  return {run:(path,options)=>ctx.readOnlyFetch(path,options), waits,
          stats:()=>({calls,cancels})};
}
test("interactive search recovers after more than five explicit busy responses",async()=>{
  const h=harness([503,503,503,503,503,503,200]);
  assert.equal((await h.run("/api/search",{method:"POST"})).status,200);
  assert.deepEqual(h.stats(),{calls:7,cancels:6});
  assert.ok(h.waits.every(ms=>ms<=2000));
});
test("persistent search busy remains a hard failure within a bounded retry budget",async()=>{
  const h=harness([503]);
  assert.equal((await h.run("/api/search",{method:"POST"})).status,503);
  assert.deepEqual(h.stats(),{calls:11,cancels:10});
  assert.ok(h.waits.reduce((a,b)=>a+b,0)<=20000);
});
test("catalog and shortlist retain existing retry limits",async()=>{
  for(const [path,options] of [["/api/catalog",{}],["/api/shortlist",{method:"POST"}]]){
    const h=harness([503]);
    assert.equal((await h.run(path,options)).status,503);
    assert.deepEqual(h.stats(),{calls:6,cancels:5});
  }
});
test("mutation, other error and missing Retry-After are never retried",async()=>{
  for(const [path,options,status,header] of [
    ["/api/watches",{method:"POST"},503,"1"],
    ["/api/search",{method:"POST"},500,"1"],
    ["/api/search",{method:"POST"},503,null],
  ]){
    const h=harness([status],header);
    assert.equal((await h.run(path,options)).status,status);
    assert.deepEqual(h.stats(),{calls:1,cancels:0});
  }
});
test("aborted search stops retrying",async()=>{
  const h=harness([503]);
  const controller=new AbortController(); controller.abort();
  await assert.rejects(h.run("/api/search",{method:"POST",signal:controller.signal}),{name:"AbortError"});
  assert.equal(h.stats().calls,1);
});
