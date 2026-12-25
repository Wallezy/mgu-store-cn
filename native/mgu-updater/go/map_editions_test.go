// SPDX-License-Identifier: GPL-3.0-or-later
package main

import (
	"os"
	"path/filepath"
	"testing"
)

func mapFixture(t *testing.T) (*updater, O, map[string]*installedComp) {
	t.Helper()
	u := testUpdater(t, map[string]string{"distribution_channel": cnDistribution})
	u.unit = O{"hmi": "ID7"}
	def := cnDefinition(&cnGroups[1], "idrive-apps", "stable")
	have := map[string]*installedComp{"mgu-deploy": {id: "mgu-deploy", kind: "tool", version: "0.8.44"}}
	u.stub.installedOf = func(id string) *installedComp { return have[id] }
	feeds := O{}
	for key, ids := range mapFeeds {
		var entries []any
		for _, id := range ids {
			kind := "tool"
			if id == mapApp || id == "id7_cockpit_plus" {
				kind = "app"
			}
			version := "1.0.0"
			if key == "cockpit" {
				version = "2.0.0"
			}
			name := id + "@" + version + ".tgz"
			hash := sha256hex([]byte(name))
			c := O{"id": id, "version": version, "kind": kind, "requires": O{}, "artifact": O{"name": name, "size": float64(len(name)),
				"sha256": hash, "url": "packages/" + hash + "/" + name}}
			if id == mapApp {
				c["build"] = "unit"
			}
			entries = append(entries, c)
		}
		feeds[key] = O{"components": entries}
	}
	components := []O{{"id": mapApp, "mapEditions": feeds, "kind": "app", "version": "1.1.0"}}
	rd := &httpsReader{s: def, ctx: u.ctx}
	u.stored = []O{def}
	u.src["idrive-apps"] = &runtime{def: def, reader: rd, status: "ok", components: components}
	return u, feeds, have
}

func TestMapOwnership(t *testing.T) {
	u, feeds, have := mapFixture(t)
	if err := validateMapEditions(feeds); err != nil {
		t.Fatal(err)
	}
	have[mapApp] = &installedComp{id: mapApp, version: "1.1.0", kind: "app"}
	if m := u.maps(); m.active != "legacy" || len(m.entries("cards")) != 4 || len(m.entries("cockpit")) != 5 {
		t.Fatal("legacy selection or map package count")
	}
	row := func() O {
		rows := u.mapRows([]O{{"id": mapApp, "source": "idrive-apps", "status": "installed", "installed": "1.1.0"},
			{"id": mapRenderer, "source": "idrive-apps", "status": "update"}})
		return rows[0]
	}
	if row()["mapEdition"] != "legacy" || row()["installed"] != "1.1.0" {
		t.Fatal(row())
	}
	if res := u.requestMap("cockpit", "stale"); res == nil {
		t.Fatal("accepted changed catalog")
	}
	if res := u.handle(O{"op": "map-select", "id": mapApp, "edition": "cards"}, nil, nil); res == nil {
		t.Fatal("missing authentication")
	}
	for _, c := range u.maps().entries("cards") {
		id := str(c, "id")
		have[id] = &installedComp{id: id, version: str(c, "version"), kind: str(c, "kind")}
		u.origins[id] = O{"source": "idrive-apps", "mapEdition": "cards", "mapSha": obj(c["artifact"])["sha256"]}
	}
	if row()["status"] != "installed" || row()["mapEdition"] != "cards" {
		t.Fatal(row())
	}
	// Only the chosen feed and dependencies can generate an update.
	objList(obj(feeds["cockpit"])["components"])[0]["version"] = "3.0.0"
	if row()["status"] != "installed" {
		t.Fatal("unselected suite shown as update")
	}
	have["carplay-cards-pro"].version = "0.9.0"
	if row()["status"] != "update" {
		t.Fatal("missed plugin-only update")
	}
	if u.enqueue(O{"id": mapService, "op": "install"}) == "" {
		t.Fatal("queued stale CN service")
	}
	have["carplay-cards-pro"].version = "1.0.0"
	have[mapRenderer].version = "0.9.0"
	if row()["status"] != "update" {
		t.Fatal("missed shared renderer update")
	}
	u.unit = O{"hmi": "ID8"}
	if u.maps() != nil {
		t.Fatal("ID8 received ID7 picker")
	}
}

func TestMapDownloadAndSwitch(t *testing.T) {
	for _, key := range []string{"official", "cards", "cockpit"} {
		t.Run(key, func(t *testing.T) {
			u, _, _ := mapFixture(t)
			u.mu.Lock()
			defer u.mu.Unlock()
			entries := u.maps().entries(key)
			item := O{"id": mapApp, "source": "idrive-apps", "mapEdition": key, "mapRelease": mapRelease(entries), "fromEdition": ""}
			u.busy = O{"id": mapApp}
			downloads, calls := 0, 0
			bad := true
			u.fetcher.stub = func(r req) (*got, error) {
				downloads++
				name := r.name
				if bad {
					name = "bad"
				}
				return &got{data: []byte(name), inMemory: true}, nil
			}
			u.stub.checkUids = func() {}
			u.stub.deployTool = func(args []string) int {
				calls++
				if args[0] != "map-switch" || args[2] != "--yes" {
					t.Error(args)
				}
				plan, err := readJSONObj(args[1])
				if err != nil || plan["edition"] != key || len(arr(plan["components"])) != len(entries) {
					t.Fatal(plan, err)
				}
				for _, c := range entries {
					name := str(obj(c["artifact"]), "name")
					got, err := os.ReadFile(filepath.Join(filepath.Dir(args[1]), name))
					if err != nil || string(got) != name {
						t.Fatal(name, err)
					}
				}
				return 0
			}
			if u.mapTransaction(item) == nil || calls != 0 {
				t.Fatal("unverified map data reached deploy")
			}
			downloads, bad = 0, false
			if err := u.mapTransaction(item); err != nil || calls != 1 || downloads != len(entries) {
				t.Fatal(err, calls, downloads)
			}
			if exists(filepath.Join(u.conf["state_dir"], "map-download")) {
				t.Fatal("left staging directory")
			}
		})
	}
}

func TestMapCatalogBoundaries(t *testing.T) {
	u, feeds, _ := mapFixture(t)
	rt := u.src["idrive-apps"]
	doc := O{"mode": "catalog", "distribution": cnDistribution, "components": rt.components}
	rt.components[0]["artifact"] = O{"url": "packages/map.tgz"}
	if err := cnValidateCatalog(rt.def, doc); err != nil {
		t.Fatal(err)
	}
	art := obj(u.maps().entries("cockpit")[0]["artifact"])
	art["url"] = "https://github.com/foreign/release.tgz"
	if err := cnValidateCatalog(rt.def, doc); err == nil {
		t.Fatal("nested external package")
	}
	delete(feeds, "cards")
	if err := validateMapEditions(feeds); err == nil {
		t.Fatal("incomplete variants")
	}
}

func TestMapSwitchIsAPrefetchAndBatchBoundary(t *testing.T) {
	for _, edition := range []string{"official", "cards", "cockpit", "remove"} {
		u, _, _ := mapFixture(t)
		request := O{"op": "install", "id": mapApp, "source": "idrive-apps", "mapEdition": edition}
		u.queue = []O{{"op": "install", "id": "first"}, request, {"op": "install", "id": "after"}}
		if order := u.upcoming(); len(order) != 1 || order[0]["id"] != "first" {
			t.Fatalf("%s: queued switch included in batch: %v", edition, order)
		}
		u.queue = u.queue[2:]
		u.beginTurn(request)
		if order := u.upcoming(); len(order) != 0 {
			t.Fatalf("%s: prefetch during switch: %v", edition, order)
		}
		u.endTurn()
		if order := u.upcoming(); len(order) != 1 || order[0]["id"] != "after" {
			t.Fatalf("%s: next item lost: %v", edition, order)
		}
	}
}

func TestMapSwitchWaitsForBatchedMember(t *testing.T) {
	u, _, _ := mapFixture(t)
	u.batch = &batch{items: []*batchItem{{item: O{"id": mapRenderer, "op": "install"}}}}
	if why := u.requestMap("cards", mapRelease(u.maps().entries("cards"))); why != "a map change is already in progress" {
		t.Fatalf("map choice during batch: %v", why)
	}
}
