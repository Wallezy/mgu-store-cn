package main

// CN catalogs retain their installed source identities across channel changes.
// Normalization stays in memory so a failed updater trial preserves the owner's files.
import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"net/url"
	"path/filepath"
	"sort"
	"strings"
)

const cnDistribution = "walle-cn"
const cnRoot = "https://mgu.walle.pw/mgu/cn/"

type cnGroup struct {
	id, repo, fork string
	builtin        bool
}

var cnGroups = []cnGroup{
	{"mgu-store", "robertnisipeanu/mgu-store", "wallezy/mgu-store-cn", true},
	{"idrive-apps", "robertnisipeanu/idrive-apps", "wallezy/idrive-apps-cn", false},
}

func cnEnabled(conf map[string]string) bool   { return conf["distribution_channel"] == cnDistribution }
func cnChannel(conf map[string]string) string { return confOr(conf, "release_channel", "stable") }
func cnBase(channel string) (string, error) {
	switch channel {
	case "stable":
		return cnRoot, nil
	case "beta":
		return cnRoot + "beta/", nil
	}
	return "", fmt.Errorf("unknown CN release channel")
}
func cnGithubURL(raw string) bool {
	u, err := url.Parse(raw)
	if err != nil {
		return false
	}
	host := strings.TrimSuffix(strings.ToLower(u.Hostname()), ".")
	for _, d := range []string{"github.com", "githubusercontent.com", "githubassets.com", "github.io", "ghcr.io"} {
		if host == d || strings.HasSuffix(host, "."+d) {
			return true
		}
	}
	return false
}
func cnGroupOf(def O) *cnGroup {
	for i := range cnGroups {
		g := &cnGroups[i]
		if def["type"] == "github" {
			ch := str(def, "channel")
			repo := strings.ToLower(str(def, "repo"))
			if (ch == "" || ch == "releases") && (repo == g.repo || repo == g.fork) {
				return g
			}
		} else if def["type"] == "https" {
			for _, base := range []string{cnRoot, cnRoot + "beta/", "https://mgu.walle.pw/mgu/", "https://walle-mgu.oss-cn-hangzhou.aliyuncs.com/mgu/", "https://walle-jenkins.oss-cn-beijing.aliyuncs.com/mgu/"} {
				if def["url"] == base+g.id+"/catalog.json" {
					return g
				}
			}
		}
	}
	return nil
}
func cnDefinition(g *cnGroup, id, channel string) O {
	base, _ := cnBase(channel)
	if id == "" {
		id = g.id
	}
	d := O{"id": id, "type": "https", "url": base + g.id + "/catalog.json"}
	if g.builtin {
		d["builtin"] = true
	}
	return d
}
func cnNormalize(list []O, origins, aliases O, channel string) ([]O, error) {
	if _, err := cnBase(channel); err != nil {
		return nil, err
	}
	var out []O
	for _, s := range list {
		if cnGroupOf(s) == nil {
			out = append(out, s)
		}
	}
	for i := range cnGroups {
		g := &cnGroups[i]
		ids := map[string]bool{g.id: true}
		for _, s := range list {
			if cnGroupOf(s) == g {
				ids[str(s, "id")] = true
			}
		}
		for _, s := range out {
			if s["id"] == g.id || (g.builtin && truthy(s["builtin"])) {
				return nil, fmt.Errorf("CN source %s conflicts with a custom source", g.id)
			}
		}
		used := map[string]bool{}
		for _, v := range origins {
			id := str(obj(v), "source")
			if ids[id] {
				used[id] = true
			}
		}
		for key := range aliases {
			id := strings.SplitN(key, ":", 2)[0]
			if ids[id] {
				used[id] = true
			}
		}
		if len(used) > 1 || (g.builtin && len(used) > 0 && !used[g.id]) {
			return nil, fmt.Errorf("CN source %s has multiple or incompatible installed identities", g.id)
		}
		id := g.id
		for k := range used {
			id = k
		}
		for _, s := range out {
			if s["id"] == id {
				return nil, fmt.Errorf("CN source %s conflicts with a custom source", id)
			}
		}
		out = append(out, cnDefinition(g, id, channel))
	}
	kept := []O{}
	for _, s := range out {
		if s["type"] != "github" && !(s["type"] == "https" && cnGithubURL(str(s, "url"))) {
			kept = append(kept, s)
		}
	}
	sort.SliceStable(kept, func(i, j int) bool { return truthy(kept[i]["builtin"]) && !truthy(kept[j]["builtin"]) })
	return kept, nil
}
func cnCacheKey(def O) string {
	// The field order matches the JavaScript updater's persisted cache key.
	fields := []string{}
	for _, k := range []string{"id", "type", "repo", "channel", "url", "path"} {
		if v, ok := def[k]; ok {
			fields = append(fields, toJSON(k)+":"+toJSON(v))
		}
	}
	h := sha256.Sum256([]byte("{" + strings.Join(fields, ",") + "}"))
	return hex.EncodeToString(h[:])
}
func cnValidateListing(def O, cat *listing) error {
	return cnValidateCatalog(def, O{"mode": cat.Mode, "distribution": cat.Distribution, "releaseChannel": cat.ReleaseChannel, "components": cat.Components})
}
func cnValidateCatalog(def O, doc O) error {
	if cnGroupOf(def) == nil {
		return nil
	}
	comps, ok := doc["components"].([]any)
	if list, yes := doc["components"].([]O); yes {
		ok = true
		comps = make([]any, len(list))
		for i, c := range list {
			comps[i] = c
		}
	}
	if doc["mode"] != "catalog" || doc["distribution"] != cnDistribution || !ok || len(comps) == 0 {
		return fmt.Errorf("CN source must provide a nonempty walle-cn release catalog")
	}
	channel := "stable"
	if strings.HasPrefix(str(def, "url"), cnRoot+"beta/") {
		channel = "beta"
	}
	if orStr(str(doc, "releaseChannel"), "stable") != channel {
		return fmt.Errorf("CN catalog belongs to another release channel")
	}
	base, err := url.Parse(str(def, "url"))
	if err != nil {
		return err
	}
	prefix := base.ResolveReference(&url.URL{Path: "."}).Path
	for _, x := range comps {
		c := obj(x)
		if editions, ok := c["mapEditions"]; ok {
			if cnGroupOf(def).id != "idrive-apps" || c["id"] != mapApp {
				return fmt.Errorf("map editions require the managed map entry")
			}
			if err := validateMapEditions(obj(editions)); err != nil {
				return err
			}
		}
		a := obj(c["artifact"])
		resource := orStr(str(a, "url"), str(a, "name"))
		urls := []string{resource}
		if icon := c["icon"]; truthy(icon) {
			if s, ok := icon.(string); ok {
				urls = append(urls, s)
			} else {
				urls = append(urls, str(obj(icon), "ref"))
			}
		}
		for _, raw := range urls {
			if raw == "" {
				return fmt.Errorf("CN catalog needs a package URL")
			}
			rel, err := url.Parse(raw)
			if err != nil {
				return err
			}
			u := base.ResolveReference(rel)
			if u.Scheme != "https" || u.Host != "mgu.walle.pw" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || !strings.HasPrefix(u.Path, prefix) {
				return fmt.Errorf("CN catalog resources must use its domestic HTTPS host and prefix")
			}
		}
	}
	return nil
}
func (u *updater) cnTrialReady() bool {
	rt := u.src[selfSourceID]
	if rt == nil || rt.def["url"] != cnDefinition(&cnGroups[0], "", cnChannel(u.conf))["url"] || rt.distribution != cnDistribution || orStr(rt.releaseChannel, "stable") != cnChannel(u.conf) || rt.status != "ok" || truthy(rt.err) || !rt.answered {
		return false
	}
	for _, id := range []string{"mgu-updater", "mgu-deploy", "robertn_store"} {
		found := false
		for _, c := range rt.components {
			if c["id"] == id && truthy(obj(c["artifact"])["sha256"]) && (id != "mgu-updater" || compareVersions(str(c, "version"), u.version) >= 0) {
				found = true
			}
		}
		if !found {
			return false
		}
	}
	return true
}
func (u *updater) editionMigration() O {
	if u.conf["tool_root"] == "" {
		return nil
	}
	root := filepath.Join(u.conf["tool_root"], "mgu-deploy", "edition-migrations")
	file := filepath.Join(root, "active.json")
	marker, err := readJSONObj(file)
	if err != nil || !sha256Re.MatchString(str(marker, "id")) {
		if exists(file) {
			return O{"id": "unknown", "phase": "recovery-needed"}
		}
		return nil
	}
	journal, _ := readJSONObj(filepath.Join(root, str(marker, "id"), "journal.json"))
	return O{"id": marker["id"], "phase": orStr(str(journal, "phase"), "recovery-needed")}
}
func migrationReason(m O) string {
	return fmt.Sprintf("edition migration %s is %s; finish or restore it before another change", str(m, "id"), str(m, "phase"))
}
