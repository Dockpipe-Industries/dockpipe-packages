package appserversupervisor

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"reflect"
	"testing"
)

func TestSkillSettingsExcludeAmbiguousAndManagedEntries(t *testing.T) {
	root := t.TempDir()
	profile := sha256.Sum256([]byte("profile"))
	enabled := fixtureSkill(root, "enabled", "one")
	disabled := fixtureSkill(root, "disabled", "two")
	disabled.Enabled = false
	disabled.Scope = "user"
	managed := fixtureSkill(root, "managed", "three")
	managed.Scope = "admin"
	plugin := fixtureSkill(root, "plugin", "four")
	plugin.PluginID = "private"
	duplicate := fixtureSkill(root, "ENABLED", "five")
	duplicate.Enabled = false
	alias := fixtureSkill(root, "alias", "two")
	rows := []skillFixtureMetadata{enabled, disabled, managed, plugin}
	raw := encodeSkillFixture(t, root, rows)
	settings, err := projectSkillSettings(raw, root, profile)
	if err != nil || len(settings) != 2 {
		t.Fatalf("settings projection failed: %v, %d", err, len(settings))
	}
	if settings[0].option().Text != "enabled · repo · Enabled" || settings[1].option().Text != "disabled · user · Disabled" {
		t.Fatal("settings did not show names, scope and effective state")
	}
	other, err := projectSkillSettings(raw, root, sha256.Sum256([]byte("other")))
	if err != nil || settings[0].option().ID == other[0].option().ID {
		t.Fatal("the same selection was valid in two profiles")
	}
	collisions := encodeSkillFixture(t, root, append(rows, duplicate, alias))
	if options, err := projectSkillSettings(collisions, root, profile); err != nil || len(options) != 0 {
		t.Fatal("ambiguous settings remained selectable")
	}
	enabled.Enabled = nil
	if _, err := projectSkillSettings(encodeSkillFixture(t, root, []skillFixtureMetadata{enabled}), root, profile); err == nil {
		t.Fatal("incomplete catalog accepted")
	}
}

func TestSkillSettingRechecksBeforeAndAfterWrite(t *testing.T) {
	for _, scenario := range []string{"enable", "disable", "renamed", "removed", "already changed", "profile changed",
		"invalid reply", "rule conflict", "replacement", "lost selection"} {
		t.Run(scenario, func(t *testing.T) {
			s, child, scanner := initializedStableLifecycle(t)
			client := requireLifecycleClient(t, s)
			client.profileDigest = sha256.Sum256([]byte("profile"))
			workspace := t.TempDir()
			enable := scenario == "enable" || scenario == "rule conflict"
			row := fixtureSkill(workspace, "sample", "chosen")
			row.Enabled = !enable
			current := []skillFixtureMetadata{row}
			settings, err := projectSkillSettings(encodeSkillFixture(t, workspace, current), workspace, client.profileDigest)
			if err != nil || len(settings) != 1 {
				t.Fatal("failed to create settings choice")
			}
			request := SkillSettingRequest{Expected: settings[0].option(), Enable: enable}
			stale := true
			switch scenario {
			case "renamed":
				current[0].Name = "renamed"
			case "removed":
				current = []skillFixtureMetadata{}
			case "already changed":
				current[0].Enabled = enable
			case "profile changed":
				client.profileDigest = sha256.Sum256([]byte("another"))
			default:
				stale = false
			}
			completed := make(chan error, 1)
			go func() {
				completed <- s.applySkillSetting(context.Background(), workspace, request)
			}()
			expectSkillList(t, scanner, 2, workspace)
			writeSkillFixture(t, child, 2, encodeSkillFixture(t, workspace, current))
			if stale {
				if err := <-completed; !errors.Is(err, ErrSkillSettingStale) {
					t.Fatalf("stale write result: %v", err)
				}
				return
			}
			params := requestParams(t, lifecycleRequest(t, scanner, "skills/config/write", 3))
			if !reflect.DeepEqual(params, map[string]any{"path": row.Path, "enabled": enable}) {
				t.Fatalf("unexpected write target: %v", params)
			}
			if scenario == "invalid reply" {
				writeSkillFixture(t, child, 3, json.RawMessage(`{"effectiveEnabled":null}`))
			} else {
				reply, err := json.Marshal(map[string]bool{"effectiveEnabled": enable})
				if err != nil {
					t.Fatal(err)
				}
				writeSkillFixture(t, child, 3, reply)
				expectSkillList(t, scanner, 4, workspace)
				current[0].Enabled = enable
				switch scenario {
				case "rule conflict":
					current[0].Enabled = !enable
				case "replacement":
					current[0].Description = "changed"
				case "lost selection":
					current = []skillFixtureMetadata{}
				}
				writeSkillFixture(t, child, 4, encodeSkillFixture(t, workspace, current))
			}
			err = <-completed
			if scenario == "enable" || scenario == "disable" {
				if err != nil {
					t.Fatal(err)
				}
			} else if !errors.Is(err, ErrSkillSettingUnconfirmed) {
				t.Fatalf("unexpected write outcome: %v", err)
			}
		})
	}
}
