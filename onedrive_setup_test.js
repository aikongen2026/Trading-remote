const assert=require('node:assert/strict');
const {parseToken,summary}=require('./static/onedrive-setup.js');
assert.deepEqual(parseToken('{"access_token":"a","refresh_token":"b","expiry":"c"}'),{access_token:"a",refresh_token:"b",expiry:"c"});
for(const bad of ['not json','{}','{"refresh_token":"b","expiry":"c"}','[]'])assert.throws(()=>parseToken(bad));
assert.match(summary({destination:"AI/TR bots/Lagring",rclone:{connected:false}}),/IKKE TILKOBLET/);
assert.match(summary({destination:"AI/TR bots/Lagring",rclone:{connected:true,last_success_utc:"2026-12-03"}}),/2026-12-03/);
assert.match(summary({rclone:{connected:true}}),/Ingen ennå/);
console.log('server OneDrive setup tests passed');
