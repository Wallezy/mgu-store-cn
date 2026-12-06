'use strict';

// Exercise the real tool packer with synthetic build outputs; no vehicle or SDK.
const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const cp = require('child_process');
const crypto = require('crypto');
const { untar } = require('../../../tools/oap_link.js');
const root = path.resolve(__dirname, '../../..');
const source = path.join(root, 'native/mgu-render');
const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'renderer-package-'));

try {
    const manifest = JSON.parse(fs.readFileSync(path.join(source, 'component.json')));
    const config = fs.readFileSync(path.join(source, 'mgu-render.conf'), 'utf8');
    const command = config.match(/^foreground_gate\s*=\s*(\S+)\s*$/m);
    assert(command, 'the renderer config names its foreground gate');
    const gate = path.posix.relative('/var/opt/mgu-render/current', command[1]);
    assert.strictEqual(gate, 'foreground_gate');
    const entry = manifest.files.find((f) => f.path === gate);
    assert(entry, 'the configured native foreground gate must be shipped');
    assert.strictEqual(entry.from, 'build/target/foreground_gate');
    assert.strictEqual(entry.mode, '0755');

    // The native program writes reports on fd 3, with the wrapper forwarding arguments.
    const executable = Buffer.from('#!/bin/sh\nprintf "foreground %s\\n" "$1" >&3\n');
    const staged = path.join(temp, 'source');
    const copy = (from) => {
        const dest = path.join(staged, from);
        fs.mkdirSync(path.dirname(dest), { recursive: true });
        fs.writeFileSync(dest, from.startsWith('build/target/') ? executable :
            fs.readFileSync(path.join(source, from)));
    };
    manifest.files.forEach((f) => copy(f.from || f.path));
    manifest.units.forEach((u) => copy(u.from || u.name));
    manifest.dropins.forEach((d) => copy(d.from || d.name));
    manifest.build = [];
    fs.writeFileSync(path.join(staged, 'component.json'), JSON.stringify(manifest));
    const packed = cp.spawnSync(process.execPath, [path.join(root, 'deploy/hu'), 'artifact',
        staged, '--out', temp], { encoding: 'utf8' });
    assert.strictEqual(packed.status, 0, packed.stderr);
    const members = untar(fs.readFileSync(path.join(temp, `${manifest.id}@${manifest.version}.tgz`)));
    const member = members.find((m) => m.name === `files/${gate}`);
    assert(member, 'the archive contains the configured foreground gate');
    assert(member.data.equals(executable), 'the archive holds the native build output');
    const installed = JSON.parse(members.find((m) => m.name === 'component.json').data);
    const file = installed.files.find((f) => f.path === gate);
    assert.strictEqual(file.mode, '0755');
    assert.strictEqual(file.sha256, crypto.createHash('sha256').update(member.data).digest('hex'));

    const current = path.join(temp, 'current');
    fs.mkdirSync(current);
    [gate, 'foreground_gate.js'].forEach((name) => {
        const data = members.find((m) => m.name === `files/${name}`).data;
        fs.writeFileSync(path.join(current, name), data, { mode: name === gate ? 0o755 : 0o644 });
    });
    const native = cp.spawnSync(path.join(current, gate), ['12345'],
        { stdio: ['ignore', 'pipe', 'pipe', 'pipe'] });
    assert.strictEqual(native.status, 0, String(native.stderr));
    assert.strictEqual(native.output[3].toString(), 'foreground 12345\n');
    const wrapper = cp.spawnSync(process.execPath, [path.join(current, 'foreground_gate.js'), '12345'],
        { stdio: ['ignore', 'pipe', 'pipe', 'pipe'] });
    assert.strictEqual(wrapper.status, 0, String(wrapper.stderr));
    assert.strictEqual(wrapper.output[3].toString(), 'foreground 12345\n');
    console.log('renderer package: configured executable, hash, mode and legacy wrapper pass');
} finally {
    fs.rmSync(temp, { recursive: true, force: true });
}
