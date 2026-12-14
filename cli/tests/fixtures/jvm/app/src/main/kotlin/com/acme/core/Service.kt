package com.acme.core

import com.acme.util.Clock as UtilClock
import com.acme.util.*
import kotlinx.coroutines.launch

class Service(val clock: UtilClock)

fun helper() = Strings.trim(" x ")
