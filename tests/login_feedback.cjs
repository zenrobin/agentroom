const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const html=fs.readFileSync('app/static/owner.html','utf8');
const snippet=html.slice(html.indexOf('  function loginCooldown('),html.indexOf('  const emailFeedback='));
const context=vm.createContext({});vm.runInContext(snippet,context);
let now=100000;const button={},feedback={},saved=new Map();
const storage={getItem:k=>saved.get(k),setItem:(k,v)=>saved.set(k,v),removeItem:k=>saved.delete(k)};
const c=context.loginCooldown(button,feedback,storage,()=>now);
assert.equal(button.disabled,false);c.pending();assert.equal(c.tick(),1);c.start('120','Check your inbox');
assert.equal(button.disabled,true);assert.equal(button.textContent,'Request another link in 2:00');assert.equal(feedback.textContent,'Check your inbox');
now+=1000;c.tick();assert.equal(button.textContent,'Request another link in 1:59');
const reloaded=context.loginCooldown(button,feedback,storage,()=>now);assert.equal(reloaded.tick(),119);
now+=120000;reloaded.tick();assert.equal(button.disabled,false);assert.equal(saved.size,0);assert.match(feedback.textContent,/request another/);
c.start('nonsense','Wait');assert.equal(c.tick(),60);
c.start(new Date(now+90000).toUTCString(),'Wait');assert.equal(c.tick(),90);
c.pending();c.release();assert.equal(button.disabled,true); // Existing deadline is preserved.
console.log('PASS: server retry interval, countdown, in-flight guard, reload persistence, expiry, fallback and HTTP-date header');
