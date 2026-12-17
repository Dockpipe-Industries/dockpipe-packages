package appserversupervisor

import "crypto/sha256"

type skillSetting struct {
	metadata nativeSkillMetadata
	identity [sha256.Size]byte
	enabled  bool
}
