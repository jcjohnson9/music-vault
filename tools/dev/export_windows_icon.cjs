// Development-only SVG export. No runtime or EXE build dependency on Node.
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const sharp = require('sharp');
const folder = path.resolve(__dirname, '../../assets/icons');

async function raster(size) {
  const source = size <= 24 ? 'music_vault_small.svg' : 'music_vault.svg';
  const svg = fs.readFileSync(path.join(folder, source));
  // Render above the target resolution, including the optical small master.
  const width = size <= 24 ? 16 : 1024;
  return sharp(svg, {density: 72 * Math.max(1, Math.ceil(4 * size / width))})
    .resize(size, size, {fit: 'contain', kernel: 'lanczos3'})
    .ensureAlpha().png({compressionLevel: 9}).toBuffer();
}

async function build() {
  const sizes = [16, 20, 24, 32, 40, 48, 64, 96, 128, 256];
  const header = Buffer.alloc(6 + 16 * sizes.length);
  header.writeUInt16LE(1, 2);
  header.writeUInt16LE(sizes.length, 4);
  const parts = [header];
  let offset = header.length;
  for (const [i, size] of sizes.entries()) {
    const png = await raster(size);
    const cursor = 6 + 16 * i;
    header[cursor] = header[cursor + 1] = size % 256;
    header.writeUInt16LE(1, cursor + 4);
    header.writeUInt16LE(32, cursor + 6);
    header.writeUInt32LE(png.length, cursor + 8);
    header.writeUInt32LE(offset, cursor + 12);
    parts.push(png);
    offset += png.length;
  }
  const master = await raster(1024);
  fs.writeFileSync(path.join(folder, 'music_vault_icon.png'), master);
  fs.writeFileSync(path.join(folder, 'music_vault.ico'), Buffer.concat(parts));
  console.log('Exported the 1024 px mark and ' + sizes.length + ' Windows sizes.');
}

build().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
