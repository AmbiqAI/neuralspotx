# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, Ambiq
include_guard(GLOBAL)

# The generated Ninja edge names this configure. A reconfigure changes the
# command and Ninja relinks before publishing an image for the new graph.
string(RANDOM LENGTH 32 ALPHABET 0123456789abcdef generation)
set_property(GLOBAL PROPERTY NSX_FLASH_GENERATION "${generation}")

function(nsx_register_flash_image app_target)
    if(NOT NSX_TOOLCHAIN_FAMILY STREQUAL "gcc" OR NOT CMAKE_GENERATOR STREQUAL "Ninja"
        OR NOT NSX_BOARD MATCHES "^[A-Za-z0-9_-]+$" OR NOT NSX_SOC_FAMILY MATCHES "^[A-Za-z0-9_-]+$")
        return()
    endif()
    set(dir "${CMAKE_BINARY_DIR}/nsx/flash")
    set(policy "${CMAKE_CURRENT_FUNCTION_LIST_DIR}/${NSX_SOC_FAMILY}/${NSX_BOARD}.json")
    set(descriptor "${CMAKE_SOURCE_DIR}/boards/${NSX_BOARD}/board.yaml")
    if(NOT EXISTS "${policy}" OR NOT EXISTS "${descriptor}")
        return()
    endif()
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${descriptor}" "${policy}")
    file(READ "${policy}" binding)
    string(JSON board GET "${binding}" board)
    if(NOT board STREQUAL NSX_BOARD)
        message(FATAL_ERROR "Flash policy ${policy} declares board '${board}', expected '${NSX_BOARD}'")
    endif()
    string(JSON expected GET "${binding}" descriptor_sha256)
    file(SHA256 "${descriptor}" actual)
    if(NOT actual STREQUAL expected)
        return()
    endif()
    set(writer "${CMAKE_CURRENT_FUNCTION_LIST_DIR}/write_image.cmake")
    set_property(TARGET ${app_target} APPEND PROPERTY LINK_DEPENDS "${policy}" "${writer}")
    get_property(generation GLOBAL PROPERTY NSX_FLASH_GENERATION)
    set(args "")
    if(CMAKE_OBJCOPY)
        list(APPEND args "-DBIN=$<TARGET_FILE_DIR:${app_target}>/${app_target}.bin")
    endif()
    add_custom_command(TARGET ${app_target} POST_BUILD
        BYPRODUCTS "${dir}/${app_target}/image.json"
        COMMAND "${CMAKE_COMMAND}" "-DOUTPUT_DIR=${dir}" "-DTARGET_NAME=${app_target}"
            "-DAPP=${CMAKE_SOURCE_DIR}" "-DBUILD=${CMAKE_BINARY_DIR}" "-DCONFIG=$<CONFIG>"
            "-DGENERATION=${generation}" "-DPOLICY=${policy}" "-DBOARD=${board}" "-DELF=$<TARGET_FILE:${app_target}>" ${args} -P "${writer}"
        VERBATIM)
endfunction()
