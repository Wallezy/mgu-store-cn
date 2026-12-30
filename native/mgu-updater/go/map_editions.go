// SPDX-License-Identifier: GPL-3.0-or-later
package main

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
)

const mapApp = "robertn_waze_cluster"
const mapRenderer = "cluster-render"
const mapService = "waze-on-cluster"

var mapFeeds = map[string][]string{
	"official": {mapRenderer, mapService, mapApp},
	"cockpit":  {mapRenderer, mapService, mapApp, "cockpit-fullview", "id7_cockpit_plus"},
	"cards":    {"carplay-cards-pro"},
}

func mapMember(id string) bool {
	return contains(mapFeeds["cockpit"], id) || id == "carplay-cards-pro"
}

// Nested variants never become independent install candidates. Only the
// managed ID7 source can supply them, and every URL is content-addressed.
func validateMapEditions(feeds O) error {
	if len(feeds) != len(mapFeeds) {
		return errors.New("incomplete map edition list")
	}
	for key, ids := range mapFeeds {
		feed := obj(feeds[key])
		entries := arr(feed["components"])
		if len(entries) != len(ids) {
			return fmt.Errorf("invalid %s map edition", key)
		}
		for i, id := range ids {
			c := obj(entries[i])
			a := obj(c["artifact"])
			name := id + "@" + str(c, "version") + ".tgz"
			sha := str(a, "sha256")
			size, _ := num(a, "size")
			kind := "tool"
			if id == mapApp || id == "id7_cockpit_plus" {
				kind = "app"
			}
			if c["id"] != id || c["kind"] != kind || !isSemver(c["version"]) ||
				!sha256Re.MatchString(sha) || a["name"] != name || size <= 0 || size > 64<<20 ||
				float64(int64(size)) != size || a["url"] != "packages/"+sha+"/"+name ||
				c["path"] != nil || a["index"] != nil || obj(c["requires"]) == nil {
				return fmt.Errorf("invalid %s map package %s", key, id)
			}
			for dep, min := range obj(c["requires"]) {
				if !(mapMember(dep) || dep == "mgu-deploy") || dep == id || !isSemver(min) {
					return fmt.Errorf("invalid %s map requirement %s", key, dep)
				}
			}
		}
	}
	return nil
}

type mapCatalog struct {
	rt     *runtime
	feeds  O
	active string
}

func (u *updater) maps() *mapCatalog {
	if !cnEnabled(u.conf) || u.unitHmi() != "ID7" {
		return nil
	}
	for _, def := range u.stored {
		group := cnGroupOf(def)
		rt := u.src[str(def, "id")]
		if group == nil || group.id != "idrive-apps" || rt == nil || def["type"] != "https" {
			continue
		}
		for _, c := range rt.components {
			if c["id"] != mapApp || c["mapEditions"] == nil {
				continue
			}
			active := str(obj(u.origins[mapApp]), "mapEdition")
			if active == "" && u.installedVersion(mapApp, "app") != "" {
				active = "legacy"
			}
			return &mapCatalog{rt, obj(c["mapEditions"]), active}
		}
	}
	return nil
}

func (m *mapCatalog) entries(key string) []O {
	entries := objList(obj(m.feeds[key])["components"])
	if key == "cards" {
		entries = append(m.entries("official"), entries...)
	}
	return entries
}

func (m *mapCatalog) managed() bool {
	return m != nil && len(mapFeeds[m.active]) != 0
}

func queueUnit(item O) string {
	return orStr(str(item, "unit"), unitOr(item))
}

func (u *updater) mapLocked(id string) bool {
	if !cnEnabled(u.conf) || !mapMember(id) {
		return false
	}
	if obj(u.origins[mapApp])["mapEdition"] != nil || u.busy["mapEdition"] != nil {
		return true
	}
	for _, q := range u.queue {
		if q["mapEdition"] != nil {
			return true
		}
	}
	return false
}

func mapRelease(entries []O) string {
	return sha256hex([]byte(toJSON(entries)))
}

func (u *updater) mapUpdate(entries []O) (bool, error) {
	update := false
	for _, c := range entries {
		id := str(c, "id")
		have := u.installedVersion(id, str(c, "kind"))
		if have == "" || compareVersions(have, str(c, "version")) < 0 {
			update = true
			continue
		}
		if have != c["version"] || obj(u.origins[id])["mapSha"] != obj(c["artifact"])["sha256"] {
			return false, fmt.Errorf("%s: map release differs from the installed version", id)
		}
	}
	return update, nil
}

// Present one update for the selected set, even when only its renderer
// changed. A legacy installation stays on its own listing until selection.
func (u *updater) mapRows(rows []O) []O {
	m := u.maps()
	if m == nil {
		return rows
	}
	source := str(m.rt.def, "id")
	out := make([]O, 0, len(rows))
	for _, row := range rows {
		id := str(row, "id")
		if m.managed() && id != mapApp && mapMember(id) && row["source"] == source {
			continue
		}
		out = append(out, row)
		if id != mapApp || row["source"] != source || truthy(row["blocked"]) {
			continue
		}
		var options []O
		for _, key := range []string{"official", "cockpit", "cards"} {
			entries := m.entries(key)
			if len(entries) == 0 {
				continue
			}
			last := entries[len(entries)-1]
			var total float64
			for _, c := range entries {
				size, _ := num(obj(c["artifact"]), "size")
				total += size
				if key == m.active && contains(u.pending, str(c, "id")) {
					row["pendingReboot"] = true
				}
			}
			option := O{"key": key, "version": last["version"], "release": mapRelease(entries), "size": total}
			options = append(options, option)
			if m.active == key || (m.active == "" && key == "official") {
				row["version"] = last["version"]
				row["size"] = total
				row["previous"] = nil
				row["releaseNotes"] = []any{}
				row["requiredAlone"] = []any{}
				if m.active == key {
					update, err := u.mapUpdate(entries)
					row["installed"] = u.installedVersion(str(last, "id"), str(last, "kind"))
					row["status"] = "installed"
					if err != nil {
						row["problem"] = err.Error()
					} else if update {
						row["status"] = "update"
						option["update"] = true
					}
				}
			}
		}
		row["mapChoices"] = options
		row["mapEdition"] = m.active
	}
	return out
}

// A switch is a single queue entry. Bind the displayed component hashes,
// channel and previous choice, including across an updater handover.
func (u *updater) requestMap(key, release string) any {
	m := u.maps()
	if m == nil || u.rebooting || u.asked(mapApp) {
		return "map selection unavailable or already in progress"
	}
	if compareVersions(u.installedVersion("mgu-deploy", "tool"), "0.8.44") < 0 {
		return "update the deploy tool first"
	}
	if key == "remove" {
		if !m.managed() {
			return "no selected map to remove"
		}
	} else if len(mapFeeds[key]) == 0 || release != mapRelease(m.entries(key)) {
		return "map catalog changed, select again"
	}
	for _, queued := range append(append(u.batch.requests(), u.queue...), u.busy) {
		if queued != nil && mapMember(queueUnit(queued)) {
			return "a map change is already in progress"
		}
	}
	item := O{"op": "install", "id": mapApp, "source": m.rt.def["id"], "mapEdition": key,
		"mapRelease": release, "fromEdition": m.active}
	if why := u.enqueue(item); why != "" {
		return why
	}
	u.changed()
	if u.busy == nil {
		u.next()
	}
	return nil
}

func (u *updater) checkMapPlan(m *mapCatalog, key string, entries []O) error {
	for _, id := range append(append([]string{}, mapFeeds["cockpit"]...), mapFeeds["cards"]...) {
		if u.installedVersion(id, "") != "" {
			if holder := u.holder(id); holder != "" && holder != m.rt.def["id"] {
				return errors.New(u.installedWhy(id, nil))
			}
		}
	}
	if key == m.active {
		if _, err := u.mapUpdate(entries); err != nil {
			return err
		}
	}
	versions := map[string]string{"mgu-deploy": u.installedVersion("mgu-deploy", "tool")}
	for _, c := range entries {
		versions[str(c, "id")] = str(c, "version")
	}
	for _, c := range entries {
		for dep, min := range obj(c["requires"]) {
			if versions[dep] == "" || compareVersions(versions[dep], jsStr(min)) < 0 {
				return fmt.Errorf("%s needs %s %s", str(c, "id"), dep, min)
			}
		}
	}
	return nil
}

func (u *updater) downloadMap(rt *runtime, entry O, dir string) error {
	a := obj(entry["artifact"])
	file := filepath.Join(dir, str(a, "name"))
	size, _ := num(a, "size")
	assign(u.busy, O{"phase": "download", "progress": 0, "total": size})
	u.changed()
	// Each entry is a validated, content-addressed package in the same
	// foreground transaction. Keep all files together until map-switch.
	progress := func(bytes int64, _ any) {
		u.locked(func() {
			u.busy["progress"] = bytes
			u.progressed()
		})
	}
	opts := artOpts{work: work{kind: turnWork}, to: func(int64) (string, error) { return file, nil }}
	var g *got
	var err error
	u.unlocked(func() { g, err = rt.reader.artifact(entry, progress, opts) })
	if err != nil {
		return err
	}
	if g.length() != int64(size) || g.sha256() != str(a, "sha256") {
		return fmt.Errorf("%s: map download size or SHA-256 mismatch", str(entry, "id"))
	}
	if g.inMemory {
		return os.WriteFile(file, g.data, 0600)
	}
	if g.file != file {
		return errors.New("unexpected map download path")
	}
	return nil
}

func (u *updater) mapTransaction(item O) error {
	m := u.maps()
	key := str(item, "mapEdition")
	if m == nil || item["source"] != m.rt.def["id"] || item["fromEdition"] != m.active {
		return errors.New("map selection changed, select again")
	}
	entries := m.entries(key)
	if key != "remove" && (len(mapFeeds[key]) == 0 || mapRelease(entries) != item["mapRelease"]) {
		return errors.New("map catalog changed, select again")
	}
	if err := u.checkMapPlan(m, key, entries); err != nil {
		return err
	}
	dir := filepath.Join(u.conf["state_dir"], "map-download")
	if err := os.RemoveAll(dir); err != nil {
		return err
	}
	if err := os.MkdirAll(dir, 0700); err != nil {
		return err
	}
	defer os.RemoveAll(dir)
	for _, c := range entries {
		if err := u.downloadMap(m.rt, c, dir); err != nil {
			return err
		}
	}
	// Downloads release the updater lock. A catalog refresh can supersede
	// the selection while its packages are in flight.
	now := u.maps()
	if now == nil || now.rt != m.rt || now.active != m.active || mapRelease(now.entries(key)) != mapRelease(entries) {
		return errors.New("map selection changed during download")
	}
	plan := O{"schema": 1, "source": item["source"], "edition": key, "before": m.active, "components": entries}
	file := filepath.Join(dir, "plan.json")
	if err := writeDurable(file, toJSON(plan)); err != nil {
		return err
	}
	u.busy["phase"] = "install"
	u.changed()
	code := u.deployTool([]string{"map-switch", file, "--yes"})
	u.checkUids()
	if code != 0 {
		return fmt.Errorf("map switch failed (%d) %s", code, u.deployError)
	}
	return nil
}

func (u *updater) reloadMapOrigins() error {
	origins, err := readJSONObj(filepath.Join(u.conf["state_dir"], "origins.json"))
	if err != nil {
		return err
	}
	for id := range u.origins {
		if mapMember(id) {
			delete(u.origins, id)
		}
	}
	for id, record := range origins {
		if mapMember(id) {
			u.origins[id] = record
		}
	}
	return nil
}

func (u *updater) recoverMapSwitch() {
	if !exists(filepath.Join(u.conf["tool_root"], "mgu-deploy", "map-switch", "active.json")) {
		return
	}
	if u.deployTool([]string{"map-recover", "--yes"}) != 0 {
		u.errors[mapApp] = "map recovery pending: " + u.deployError
	} else if err := u.reloadMapOrigins(); err != nil {
		u.errors[mapApp] = err.Error()
	}
}

func (u *updater) switchMap(item O) {
	err := u.mapTransaction(item)
	if err != nil {
		u.recoverMapSwitch()
	}
	// The deploy process commits origins atomically before returning. A
	// terminated process may already have committed, so always re-read it.
	if err == nil || exists(filepath.Join(u.conf["state_dir"], "origins.json")) {
		if reload := u.reloadMapOrigins(); reload != nil {
			err = reload
		}
	}
	if err != nil {
		u.errors[mapApp] = err.Error()
		logLine("map selection: " + err.Error())
	}
	u.refresh(false)
	u.busy = nil
	u.saveOrigins()
	u.changed()
}
