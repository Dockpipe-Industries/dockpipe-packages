package appserversupervisor

// SkillSettingRequest binds an explicit profile change to a reviewed settings row.
// The caller cannot supply a native path or a name-based rule.
type SkillSettingRequest struct {
	Expected InspectionOption
	Enable   bool
}
