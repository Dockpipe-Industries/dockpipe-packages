package appserversupervisor

// InputReference is an opaque, bounded reference. CAS-05 never accepts or
// retains prompt text; a later adapter is responsible for resolving a ref.
type InputReference string
