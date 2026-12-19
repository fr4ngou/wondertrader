#include "../Includes/WTSSessionInfo.hpp"
#include "gtest/gtest/gtest.h"

USING_NS_WTP;

TEST(test_session, test_allday)
{
	WTSSessionInfo* sInfo = WTSSessionInfo::create("ALLDAY", "ALLDAY", 0);
	sInfo->addTradingSection(0, 2400);

	EXPECT_EQ(sInfo->timeToMinutes(0), 0);
	EXPECT_EQ(sInfo->minuteToTime(0), 0);
	// With zero offset the session preserves its raw 00:00 and 24:00 boundaries.
	EXPECT_EQ(sInfo->minuteToTime(1440), 2400);

	EXPECT_EQ(sInfo->getOpenTime(), 0);
	EXPECT_EQ(sInfo->getCloseTime(true), 2400);

	EXPECT_EQ(sInfo->getTradingMins(), 1440);
	EXPECT_EQ(sInfo->getTradingSeconds(), 1440*60);

	EXPECT_TRUE(sInfo->isInTradingTime(900));
	EXPECT_TRUE(sInfo->isInTradingTime(0));
	EXPECT_TRUE(sInfo->isInTradingTime(2359));

	EXPECT_FALSE(sInfo->isLastOfSection(0));
	EXPECT_TRUE(sInfo->isLastOfSection(2400));
	EXPECT_TRUE(sInfo->isFirstOfSection(0));

	EXPECT_EQ(sInfo->offsetTime(0, true), 0);
	EXPECT_EQ(sInfo->offsetTime(0, false), 0);
	EXPECT_EQ(sInfo->offsetTime(2400, false), 2400);

	sInfo->release();
}