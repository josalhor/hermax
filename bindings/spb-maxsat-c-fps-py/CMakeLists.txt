cmake_minimum_required(VERSION 3.15)
project(hermax.core.spb_maxsat_c_fps LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)

set(SPB_ROOT "${CMAKE_CURRENT_SOURCE_DIR}/../../solvers/SPB-MaxSAT-c-FPS/code")

set(SPB_SOURCES
    "${SPB_ROOT}/Encoder.cc"
    "${SPB_ROOT}/MaxSAT.cc"
    "${SPB_ROOT}/MaxSATFormula.cc"
    "${SPB_ROOT}/MaxSATFormulaExtended.cc"
    "${SPB_ROOT}/MaxSAT_Partition.cc"
    "${SPB_ROOT}/ParserPB.cc"
    "${SPB_ROOT}/Torc.cc"
    "${SPB_ROOT}/algorithms/Alg_BLS.cc"
    "${SPB_ROOT}/algorithms/Alg_LinearSU.cc"
    "${SPB_ROOT}/algorithms/Alg_LinearSU_Clustering.cc"
    "${SPB_ROOT}/algorithms/Alg_LinearSU_Mod.cc"
    "${SPB_ROOT}/algorithms/Alg_MSU3.cc"
    "${SPB_ROOT}/algorithms/Alg_OBV.cc"
    "${SPB_ROOT}/algorithms/Alg_OLL.cc"
    "${SPB_ROOT}/algorithms/Alg_OLL_Mod.cc"
    "${SPB_ROOT}/algorithms/Alg_PartMSU3.cc"
    "${SPB_ROOT}/algorithms/Alg_WBO.cc"
    "${SPB_ROOT}/algorithms/global.cc"
    "${SPB_ROOT}/encodings/Enc_Adder.cc"
    "${SPB_ROOT}/encodings/Enc_CNetworks.cc"
    "${SPB_ROOT}/encodings/Enc_GTE.cc"
    "${SPB_ROOT}/encodings/Enc_GTECluster.cc"
    "${SPB_ROOT}/encodings/Enc_GTEIncremental.cc"
    "${SPB_ROOT}/encodings/Enc_Ladder.cc"
    "${SPB_ROOT}/encodings/Enc_MTotalizer.cc"
    "${SPB_ROOT}/encodings/Enc_SWC.cc"
    "${SPB_ROOT}/encodings/Enc_Totalizer.cc"
    "${SPB_ROOT}/encodings/Encodings.cc"
    "${SPB_ROOT}/graph/Graph.cc"
    "${SPB_ROOT}/graph/Graph_Algorithms.cc"
    "${SPB_ROOT}/graph/Graph_Communities.cc"
    "${SPB_ROOT}/clusterings/Cluster.cc"
    "${SPB_ROOT}/clusterings/Cluster_DivisiveMaxSeparate.cc"
    "${SPB_ROOT}/clusterings/SequenceStatistic.cc"
    "${SPB_ROOT}/solvers/glucose4.1/core/Solver.cc"
    "${SPB_ROOT}/solvers/glucose4.1/utils/System.cc"
    "${CMAKE_CURRENT_SOURCE_DIR}/../common/nuwls_family_native.cpp"
)

if(HERMAX_CORE_ARCHIVE)
    add_library(spb_maxsat_c_fps_core STATIC IMPORTED GLOBAL)
    set_target_properties(spb_maxsat_c_fps_core PROPERTIES IMPORTED_LOCATION "${HERMAX_CORE_ARCHIVE}")
else()
    add_library(spb_maxsat_c_fps_core STATIC ${SPB_SOURCES})
endif()

if(NOT HERMAX_CORE_ARCHIVE)
    target_include_directories(spb_maxsat_c_fps_core PUBLIC
        "${SPB_ROOT}"
        "${SPB_ROOT}/solvers/glucose4.1"
    )

    if (NOT MSVC)
        target_compile_options(spb_maxsat_c_fps_core PRIVATE -fpermissive)
    endif()

    target_compile_definitions(spb_maxsat_c_fps_core PRIVATE
        __STDC_LIMIT_MACROS
        __STDC_FORMAT_MACROS
        NSPACE=Glucose
        HERMAX_SPB
        SOLVERNAME="Glucose4.1"
        VERSION=core
    )
endif()

if(HERMAX_CORE_ONLY)
    return()
endif()

find_package(Python3 COMPONENTS Interpreter Development.Module REQUIRED)
execute_process(
  COMMAND "${Python3_EXECUTABLE}" -c "import sysconfig; print(sysconfig.get_config_var('EXT_SUFFIX') or '')"
  OUTPUT_VARIABLE PYTHON_EXTENSION_SUFFIX
  OUTPUT_STRIP_TRAILING_WHITESPACE)
if(NOT PYTHON_EXTENSION_SUFFIX)
  message(FATAL_ERROR "Could not determine the Python extension suffix")
endif()

add_library(spb_maxsat_c_fps MODULE ../common/nuwls_family_bindings.cpp)
target_compile_definitions(spb_maxsat_c_fps PRIVATE HERMAX_MODULE=spb_maxsat_c_fps HERMAX_CLASS=SPBMaxSATCFPS)
set_target_properties(spb_maxsat_c_fps PROPERTIES SUFFIX "${PYTHON_EXTENSION_SUFFIX}")
target_link_libraries(spb_maxsat_c_fps PRIVATE Python3::Module spb_maxsat_c_fps_core)

find_library(GMP_LIBRARY gmp)
find_library(GMPXX_LIBRARY gmpxx)
if(GMP_LIBRARY)
    target_link_libraries(spb_maxsat_c_fps PRIVATE ${GMP_LIBRARY})
endif()
if(GMPXX_LIBRARY)
    target_link_libraries(spb_maxsat_c_fps PRIVATE ${GMPXX_LIBRARY})
endif()

set_target_properties(spb_maxsat_c_fps PROPERTIES
    PREFIX ""
    OUTPUT_NAME "spb_maxsat_c_fps"
    LIBRARY_OUTPUT_DIRECTORY "${CMAKE_LIBRARY_OUTPUT_DIRECTORY}"
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_LIBRARY_OUTPUT_DIRECTORY}"
)
