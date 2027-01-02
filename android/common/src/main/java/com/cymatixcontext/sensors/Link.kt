package com.cymatixcontext.sensors

/** What watch and phone call each other. The data layer only connects apps
 *  with the same name that are signed with the same key. */
object Link {
    /** Declared by the phone in `res/values/wear.xml`. */
    const val PHONE = "cymatix_phone"
    const val TEXTS = "/cymatix/texts"
    const val CONFIRM = "/cymatix/confirm"
}
