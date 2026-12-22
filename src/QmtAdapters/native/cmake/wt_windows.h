#pragma once

// Keep the COM declarations provided by the original forced include. The
// Windows GDI alias would also rewrite RapidJSON's Value::GetObject() calls.
#include <objbase.h>
#include <windows.h>
#ifdef GetObject
#undef GetObject
#endif
