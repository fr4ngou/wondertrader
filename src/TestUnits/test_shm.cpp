#include "gtest/gtest/gtest.h"
#include "../WtShareHelper/WtShareHelper.h"

TEST(test_shm, test_sharehelper)
{
	const char* file = "./uft-test.share";
	ASSERT_TRUE(init_master("writer", file));
	ASSERT_TRUE(set_int32("writer", "uft_demo", "offset", 1));
	ASSERT_TRUE(set_uint32("writer", "uft_demo", "freq", 0));
	ASSERT_TRUE(set_uint32("writer", "uft_demo", "second", 10));
	ASSERT_TRUE(set_double("writer", "uft_demo", "lots", 1.0));
	ASSERT_TRUE(commit_section("writer", "uft_demo"));
	ASSERT_TRUE(init_slave("uft", file));

	EXPECT_EQ(get_int32("uft", "uft_demo", "offset"), 1);
	EXPECT_EQ(get_uint32("uft", "uft_demo", "freq"), 0);
	EXPECT_EQ(get_uint32("uft", "uft_demo", "second"), 10);
	EXPECT_EQ(get_double("uft", "uft_demo", "lots"), 1.0);
}
