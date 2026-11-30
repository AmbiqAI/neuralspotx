# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, Ambiq
include_guard(GLOBAL)
include("${CMAKE_CURRENT_LIST_DIR}/common.cmake")

# The capture contract supports the single-image sequence below.
# Comparing the direct rendering alone cannot detect a hard-coded LoadFile path.
# Reject extra commands/file references instead of guessing Commander semantics.
function(_nsx_debug_recipe_commands script out)
    string(REPLACE "\r\n" "\n" lines "${script}")
    string(REPLACE ";" "\\;" lines "${lines}")
    string(REPLACE "\n" ";" lines "${lines}")
    set(commands "")
    foreach(line IN LISTS lines)
        string(STRIP "${line}" line)
        if(line STREQUAL "" OR line MATCHES "^//")
            continue()
        endif()
        string(FIND "${line}" ";" separator)
        if(NOT separator EQUAL -1)
            nsx_debug_fail("unsupported captured recipe command separator")
        endif()
        list(APPEND commands "${line}")
    endforeach()
    set(${out} "${commands}" PARENT_SCOPE)
endfunction()

# Two exact flash sequences are accepted. The current one forces J-Link
# read-modify-write so bytes outside the image in a partially written sector
# survive. The legacy one predates that directive; apps whose vendored
# cmake/nsx still renders it keep flashing and the caller warns. The policy
# is written for the typed reader instead of re-parsing Commander syntax.
function(nsx_debug_validate_flash_recipe script binary address out_policy)
    _nsx_debug_recipe_commands("${script}" commands)
    set(load "LoadFile \"${binary}\", ${address}")
    set(preserving "ExitOnError 1" "Reset" "exec SetFlashDLNoRMWThreshold = 0xFFFFFFFF" "${load}"
        "Reset" "Go" "Exit")
    set(legacy "ExitOnError 1" "Reset" "${load}" "Reset" "Go" "Exit")
    if(commands STREQUAL preserving)
        set(${out_policy} "preserve-sectors" PARENT_SCOPE)
    elseif(commands STREQUAL legacy)
        set(${out_policy} "legacy" PARENT_SCOPE)
    else()
        nsx_debug_fail("unsupported captured flash recipe: require the standard single-image sequence, copied binary, recorded address and ExitOnError 1, with SetFlashDLNoRMWThreshold = 0xFFFFFFFF immediately before LoadFile or absent in a legacy recipe")
    endif()
endfunction()

function(nsx_debug_validate_reset_recipe script)
    _nsx_debug_recipe_commands("${script}" commands)
    set(expected "ExitOnError 1" "Reset" "Go" "Exit")
    if(NOT commands STREQUAL expected)
        nsx_debug_fail("unsupported captured SWO reset recipe: require ExitOnError 1, Reset, Go and Exit only")
    endif()
endfunction()
