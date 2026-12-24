// Capability check without opening a socket or connecting a player. Exact registry and supported
// version range must agree; a release metadata entry alone is not usable packet definitions.
const { createRequire } = require('node:module');
const path = require('node:path');
const [root, version] = process.argv.slice(2);
if (!root || !version) process.exit(2);
const req = createRequire(path.join(path.resolve(root), 'package.json'));
try {
  const data = req('minecraft-data');
  const proto = req('minecraft-protocol');
  const mineflayer = req('mineflayer');
  const versions = data.versionsByMinecraftVersion?.pc ?? {};
  const meta = versions[version];
  const mc = data(version);
  const problems = [];
  // The lists name the tested releases, not every one that works: 1.21.10 is absent between 1.21.9
  // and 1.21.11. A release inside the listed protocol range is accepted, as mineflayer does itself;
  // the data check below still refuses one without its own packet definitions.
  const covers = (list = []) => {
    if (list.includes(version)) return true;
    const known = list.map((v) => versions[v]?.version).filter(Number.isInteger);
    return Boolean(meta) && known.some((n) => n <= meta.version) && known.some((n) => n >= meta.version);
  };
  if (!meta || !mc || mc.version?.version !== meta.version || !mc.protocol || !mc.blocksArray?.length || !mc.itemsArray?.length) {
    problems.push('minecraft-data has no complete exact protocol and registries');
  }
  if (!covers(proto.supportedVersions)) problems.push('minecraft-protocol does not declare version support');
  if (!covers(mineflayer.testedVersions)) problems.push('mineflayer does not declare tested version support');
  console.log(`${version}${meta ? ` (protocol ${meta.version})` : ''}: ${problems.length ? problems.join('; ') : 'exact data and supported version declarations present; native gameplay test still required'}`);
  process.exitCode = problems.length ? 1 : 0;
} catch (err) {
  console.log(`${version}: bot dependency could not load: ${err.message}`);
  process.exitCode = 1;
}
