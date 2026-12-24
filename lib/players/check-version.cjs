// Capability check without opening a socket or connecting a player. Exact registry and supported
// version lists must agree; a release metadata entry alone is not usable packet definitions.
const { createRequire } = require('node:module');
const path = require('node:path');
const [root, version] = process.argv.slice(2);
if (!root || !version) process.exit(2);
const req = createRequire(path.join(path.resolve(root), 'package.json'));
try {
  const data = req('minecraft-data');
  const proto = req('minecraft-protocol');
  const mineflayer = req('mineflayer');
  const meta = data.versionsByMinecraftVersion?.pc?.[version];
  const mc = data(version);
  const problems = [];
  if (!meta || !mc || mc.version?.version !== meta.version || !mc.protocol || !mc.blocksArray?.length || !mc.itemsArray?.length) {
    problems.push('minecraft-data has no complete exact protocol and registries');
  }
  if (!proto.supportedVersions?.includes(version)) problems.push('minecraft-protocol does not declare version support');
  if (!mineflayer.testedVersions?.includes(version)) problems.push('mineflayer does not declare tested version support');
  console.log(`${version}${meta ? ` (protocol ${meta.version})` : ''}: ${problems.length ? problems.join('; ') : 'exact data and supported version declarations present; native gameplay test still required'}`);
  process.exitCode = problems.length ? 1 : 0;
} catch (err) {
  console.log(`${version}: bot dependency could not load: ${err.message}`);
  process.exitCode = 1;
}
