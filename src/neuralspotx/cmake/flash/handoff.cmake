# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, Ambiq
include_guard(GLOBAL)

# A completed link belongs to exactly one configuration. This also invalidates
# targets removed by a later configure, even if their executables still exist.
set(_flash_generation "${CMAKE_BINARY_DIR}/nsx/flash/generation")
if(EXISTS "${_flash_generation}" OR NSX_BOARD STREQUAL "apollo3p_evb")
    string(RANDOM LENGTH 32 ALPHABET 0123456789abcdef generation)
    file(WRITE "${_flash_generation}" "${generation}")
endif()

function(nsx_register_flash_image app_target)
    if(NOT NSX_BOARD STREQUAL "apollo3p_evb" OR NOT NSX_SOC_FAMILY STREQUAL "apollo3p"
        OR NOT NSX_TOOLCHAIN_FAMILY STREQUAL "gcc" OR NOT CMAKE_GENERATOR STREQUAL "Ninja")
        return()
    endif()
    set(dir "${CMAKE_BINARY_DIR}/nsx/flash")
    set(policy "${CMAKE_CURRENT_FUNCTION_LIST_DIR}/apollo3p_evb.json")
    set(descriptor "${CMAKE_SOURCE_DIR}/boards/${NSX_BOARD}/board.yaml")
    if(NOT EXISTS "${descriptor}")
        return()
    endif()
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${descriptor}" "${policy}")
    file(READ "${policy}" binding)
    string(JSON expected GET "${binding}" descriptor_sha256)
    file(SHA256 "${descriptor}" actual)
    if(NOT actual STREQUAL expected)
        return()
    endif()
    set(writer "${CMAKE_CURRENT_FUNCTION_LIST_DIR}/write_image.cmake")
    set_property(TARGET ${app_target} APPEND PROPERTY LINK_DEPENDS "${dir}/generation" "${policy}" "${writer}")
    set(args "")
    if(CMAKE_OBJCOPY)
        list(APPEND args "-DBIN=$<TARGET_FILE_DIR:${app_target}>/${app_target}.bin")
    endif()
    add_custom_command(TARGET ${app_target} POST_BUILD
        BYPRODUCTS "${dir}/${app_target}/image.json"
        COMMAND "${CMAKE_COMMAND}" "-DOUTPUT_DIR=${dir}" "-DTARGET_NAME=${app_target}"
            "-DAPP=${CMAKE_SOURCE_DIR}" "-DBUILD=${CMAKE_BINARY_DIR}" "-DCONFIG=$<CONFIG>"
            "-DPOLICY=${policy}" "-DELF=$<TARGET_FILE:${app_target}>" ${args} -P "${writer}"
        VERBATIM)
endfunction()
